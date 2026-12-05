// Schedules per-transport pings, samples the server clock offset, and checks browser elapsed time.
import { DEFAULT_AUDIO_POLICY, MAX_BURST_INDEX, ProtocolError, safeTime } from './protocol'
import type { AudioPolicy, ServerControl } from './protocol'

export interface ClockSample { id: number; client_receive_ms: number; offset: number; error: number; rtt: number }
export class PongTimeout extends ProtocolError {
  constructor(readonly id: number, readonly sent: number, readonly waitMs: number,
    readonly latePong = false) { super() }
}
export class HeartbeatState {
  private outstanding: { id: number; sent: number } | null = null
  private lastSend: number | null = null
  private nextId = 0
  readonly samples: ClockSample[] = []
  constructor(public policy: AudioPolicy = DEFAULT_AUDIO_POLICY) {}
  get wakeAt() {
    return this.outstanding ? this.outstanding.sent + Math.ceil(this.policy.resume_window_ms / 3) + 1
      : (this.lastSend ?? 0) + Math.ceil(this.policy.resume_window_ms / 6)
  }
  get latest() { return this.samples.at(-1) }
  due(now: number) {
    safeTime(now)
    if (this.outstanding) {
      const { id, sent } = this.outstanding
      if (now > safeTime(sent + Math.ceil(this.policy.resume_window_ms / 3))) {
        throw new PongTimeout(id, sent, now - sent)
      }
      return null
    }
    if (this.lastSend !== null && now < this.lastSend + Math.ceil(this.policy.resume_window_ms / 6)) return null
    if (this.nextId > MAX_BURST_INDEX) throw new ProtocolError()
    this.outstanding = { id: this.nextId++, sent: now }
    this.lastSend = now
    return { type: 'ping' as const, id: this.outstanding.id, client_send_ms: now }
  }
  pong(message: Extract<ServerControl, { type: 'pong' }>, now: number): ClockSample | 'invalid_sample' | null {
    safeTime(now)
    const p = this.outstanding
    if (!p || p.id !== message.id || p.sent !== message.client_send_ms) return null
    if (now > p.sent + Math.ceil(this.policy.resume_window_ms / 3)) {
      throw new PongTimeout(p.id, p.sent, now - p.sent, true)
    }
    this.outstanding = null
    const c1 = BigInt(p.sent), c4 = BigInt(now), s2 = BigInt(message.server_receive_ms), s3 = BigInt(message.server_send_ms)
    const duration = c4 - c1, rtt = duration - (s3 - s2)
    if (s3 < s2 || duration < 0n || rtt < 0n || duration >= BigInt(Math.min(this.policy.audio_lifetime_ms, this.policy.initial_lease_ms, this.policy.active_lease_ms))) return 'invalid_sample'
    const sum = (s2 - c1) + (s3 - c4)
    const offset = sum >= 0n ? sum / 2n : (sum - 1n) / 2n
    if (offset < -BigInt(Number.MAX_SAFE_INTEGER) || offset > BigInt(Number.MAX_SAFE_INTEGER)) return 'invalid_sample'
    const sample = { id: p.id, client_receive_ms: now, offset: Number(offset), error: Number((rtt + 1n) / 2n + 1n), rtt: Number(rtt) }
    this.samples.push(sample)
    if (this.samples.length > 2) this.samples.shift()
    return sample
  }
}

export class ClockInvalid extends ProtocolError {
  constructor(readonly kind: 'clock_value' | 'clock_backward' | 'clock_unstable' | 'clock_diverged',
    readonly offset?: number) { super() }
}

function validateClockValues(elapsed: number, after: number, wall: number) {
  if (!Number.isSafeInteger(elapsed) || elapsed < 0 || !Number.isSafeInteger(after) || after < 0
    || !Number.isFinite(wall)) throw new ClockInvalid('clock_value')
}

// Wall time is an invalidation signal only. It never repairs elapsed labels/deadlines.
export class BrowserElapsedClock {
  private previous: { elapsed: number; wall: number } | null = null
  constructor(private readonly elapsed: () => number, private readonly wall: () => number) {}
  read(error: number): number {
    const previous = this.previous
    let elapsed = Math.floor(this.elapsed()), wall = this.wall(), after = Math.floor(this.elapsed())
    validateClockValues(elapsed, after, wall)
    if (after < elapsed || (previous && elapsed < previous.elapsed)) throw new ClockInvalid('clock_backward')
    // A scheduling pause between clock reads is not a wall-clock correction.
    // Retry once, then refuse a sample that still cannot share one elapsed tick.
    if (after !== elapsed) {
      elapsed = after
      wall = this.wall()
      after = Math.floor(this.elapsed())
      validateClockValues(elapsed, after, wall)
      if (after < elapsed) throw new ClockInvalid('clock_backward')
      if (after > elapsed) throw new ClockInvalid('clock_unstable', after - elapsed)
    }
    const delta = previous ? (wall - previous.wall) - (elapsed - previous.elapsed) : 0
    if (previous && Math.abs(delta) > error) {
      const offset = Math.round(delta)
      throw new ClockInvalid('clock_diverged', Number.isSafeInteger(offset) ? offset : undefined)
    }
    this.previous = { elapsed, wall }
    return elapsed
  }
  reset() { this.previous = null }
}
