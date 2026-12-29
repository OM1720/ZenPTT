// Retains immutable uplink frames for replay and defines cursors for downlink intake and playback.
import { DEFAULT_AUDIO_POLICY, encodeMedia, MAX_MESSAGE_BYTES, MAX_PACKETS, MEDIA_HEADER_BYTES, MEDIA_FRAME_HEADER_BYTES, ProtocolError, safeTime, UPLINK } from './protocol'
import type { AudioFrame, AudioPolicy } from './protocol'
import { FRAME_DURATION_MS, MAX_PACKET_BYTES } from './mediaLimits'

export interface PlaybackCursor { burstIndex: number; nextSequence: number; incarnation?: string; burstId?: string; finalNextSequence?: number | null; sourceResult?: string | null; incomplete?: boolean }
export const compareCursor = (a: PlaybackCursor, b: PlaybackCursor) => a.burstIndex - b.burstIndex || a.nextSequence - b.nextSequence

interface RetainedFrame extends AudioFrame { readonly readyAt: number }
export class UplinkBuffer {
  readonly frames = new Map<number, RetainedFrame>()
  nextSequence = 0
  acknowledged = 0
  sendCursor = 0
  finalSequence: number | null = null
  pendingSkip = 0
  private lastReady = -1

  constructor(readonly burstId: string, readonly startedAt: number, readonly policy: AudioPolicy = DEFAULT_AUDIO_POLICY,
    readonly offset = 0) {}

  append(packet: Uint8Array, now: number) {
    safeTime(now)
    if (now < this.lastReady || this.finalSequence !== null || this.nextSequence >= this.policy.max_burst_ms / FRAME_DURATION_MS
      || packet.length < 1 || packet.length > MAX_PACKET_BYTES) throw new ProtocolError()
    const sourceTimestampMs = safeTime(now + this.offset)
    this.expire(now)
    const sequence = this.nextSequence++
    this.lastReady = now
    this.frames.set(sequence, Object.freeze({ payload: packet.slice(), sourceTimestampMs, readyAt: now }))
  }

  refuseProduced() {
    if (this.finalSequence !== null || this.nextSequence >= this.policy.max_burst_ms / FRAME_DURATION_MS) throw new ProtocolError()
    this.nextSequence++
  }

  expire(now: number) {
    for (const [sequence, frame] of this.frames) {
      if (now - frame.readyAt > this.policy.audio_lifetime_ms) {
        this.frames.delete(sequence)
        this.pendingSkip = Math.max(this.pendingSkip, sequence + 1)
      }
    }
  }

  acknowledge(next: number): boolean {
    if (!Number.isInteger(next) || next < 0 || next > this.nextSequence) throw new ProtocolError()
    if (next <= this.acknowledged) return false
    this.acknowledged = next
    for (const sequence of this.frames.keys()) if (sequence < next) this.frames.delete(sequence)
    if (next >= this.pendingSkip) this.pendingSkip = 0
    return true
  }

  reject(first: number, next: number) {
    if (first < 0 || next < first || next > this.nextSequence) throw new ProtocolError()
    for (const sequence of this.frames.keys()) if (sequence >= first && sequence < next) this.frames.delete(sequence)
  }

  rewind() { this.sendCursor = this.acknowledged }
  end() { this.finalSequence ??= this.nextSequence }

  envelope(maxPackets = MAX_PACKETS): { bytes: Uint8Array; next: number; count: number; readyAt: number; byteFull: boolean } | null {
    const frames: AudioFrame[] = []
    let first = -1, size = MEDIA_HEADER_BYTES, readyAt = 0, byteFull = false
    for (const [sequence, frame] of this.frames) {
      if (sequence < Math.max(this.sendCursor, this.acknowledged)) continue
      if (first < 0) { first = sequence; readyAt = frame.readyAt }
      if (sequence !== first + frames.length || frames.length === maxPackets) break
      if (size + frame.payload.length + MEDIA_FRAME_HEADER_BYTES > MAX_MESSAGE_BYTES) { byteFull = true; break }
      frames.push(frame)
      size += frame.payload.length + MEDIA_FRAME_HEADER_BYTES
    }
    return first < 0 ? null : { bytes: encodeMedia(UPLINK, { burstId: this.burstId, firstSequence: first, frames }, this.policy.max_burst_ms / FRAME_DURATION_MS),
      next: first + frames.length, count: frames.length, readyAt, byteFull }
  }
}
