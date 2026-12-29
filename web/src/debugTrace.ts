// Validates detailed events before sending them to the support queue or retaining test evidence.
export const TRACE_IDENTITY_LIMIT = 4096
export const TRACE_RECORD_LIMIT = 65536
export const TRACE_RECORD_BYTES = 512
export const TRACE_BYTE_LIMIT = TRACE_RECORD_LIMIT * TRACE_RECORD_BYTES

const fields = new Set(['generation', 'operation', 'request', 'burst', 'first', 'next', 'count',
  'bytes', 'ready', 'timestamp', 'renderFrame', 'queued', 'used', 'limit', 'final', 'resolved',
  'offset', 'error', 'rtt', 'epoch', 'ordinal', 'stream', 'action', 'reason', 'kind', 'success',
  'H', 'N', 'L0', 'L', 'B', 'R', 'decoded', 'decoder', 'code', 'pingSent', 'waitMs'])
const enums = new Set(['open', 'close', 'start', 'stop', 'request', 'grant', 'cancel', 'release',
  'ready', 'enqueue', 'select', 'wait', 'call', 'return', 'throw', 'suppress', 'expire', 'skip',
  'retry', 'receive', 'register', 'reset', 'reserve', 'store', 'refuse', 'transfer', 'consume',
  'lose', 'complete', 'incomplete', 'invalid', 'timeout', 'capacity', 'clock', 'control', 'media',
  'packet', 'captured', 'encoding', 'capture', 'stopped', 'capture_started', 'capture_failed', 'capture_expired', 'quality',
  'transferred', 'played', 'lost', 'playback', 'error', 'enabled', 'disabled',
  'ping', 'pong', 'join', 'join_echo', 'resume', 'resume_rejected', 'snapshot', 'channel_state',
  'ptt_request', 'ptt_granted', 'ptt_denied', 'ptt_cancel', 'ptt_ended', 'uplink_ack', 'uplink_skip',
  'burst_end', 'burst_started', 'burst_released', 'burst_gaps', 'burst_sealed', 'listen', 'listen_reset',
  'audio_rejected', 'disconnect', 'unconfirmed', 'interrupted', 'unknown_burst', 'expired',
  'invalid_range', 'payload_mismatch', 'invalid_timestamp', 'server_busy',
  'draining', 'sealed', 'partial', 'end_missing', 'canceled', 'session_lost',
  'invalid_token', 'stale_generation', 'lifecycle', 'freeze', 'visibilitychange', 'pagehide', 'pageshow',
  'audio_discontinuity', 'capture_clock', 'queue_full', 'open_timeout', 'snapshot_timeout', 'pong_timeout',
  'websocket_error', 'websocket_close', 'send_failed', 'not_joined',
  'clock_value', 'clock_backward', 'clock_unstable', 'clock_diverged', 'late_pong'])
export type TraceEvent = 'trace_start' | 'trace_end' | 'transport' | 'clock' | 'ptt' | 'policy' |
  'producer' | 'group' | 'send' | 'ack' | 'terminal' | 'listen' | 'custody' | 'audio' | 'shutdown'
const events = new Set<TraceEvent>(['trace_start', 'trace_end', 'transport', 'clock', 'ptt', 'policy',
  'producer', 'group', 'send', 'ack', 'terminal', 'listen', 'custody', 'audio', 'shutdown'])
const enumFields = new Set(['action', 'reason', 'kind'])
export type TraceValues = Readonly<Record<string, number | boolean | null | string>>
export interface TraceIdentity { run: string; source: string; method: string; build: string }
export interface TraceRecord {
  schema: 1; ordinal: number; event: TraceEvent; at: number; values: TraceValues
}
export type TraceSink = (record: TraceRecord, rejected: number) => void

export class DebugTrace {
  private records: TraceRecord[] = []
  private readonly aliases = new Map<string, number>()
  private identity: TraceIdentity | null = null
  private segment: string | null = null
  private attempted = 0
  private dropped = 0
  private rejected = 0
  private bytes = 0
  private written = 0
  private sink?: TraceSink
  private closed = true
  private active = false
  get enabled() { return this.active }
  incomplete() { if (this.active) this.rejected++ }

  enable(identity: TraceIdentity, sink?: TraceSink) {
    if (this.active) return
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(identity.run)
      || ![identity.source, identity.method].every(value => value === 'unknown' || /^[0-9a-f]{64}$/.test(value))
      || !/^[a-zA-Z0-9._-]{1,80}$/.test(identity.build)) throw new Error('Invalid debug identity')
    this.aliases.clear()
    this.records = []; this.attempted = this.dropped = this.rejected = this.bytes = this.written = 0
    this.sink = sink
    this.identity = { ...identity }; this.segment = crypto.randomUUID()
    this.closed = false; this.active = true
    this.record('trace_start', 0, {})
  }

  alias(kind: 'incarnation' | 'burst', id: string): number {
    if (!this.active) return 0
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id)) {
      this.incomplete(); return 0
    }
    const key = `${kind}:${id}`, existing = this.aliases.get(key)
    if (existing !== undefined) return existing
    if (this.aliases.size >= TRACE_IDENTITY_LIMIT) { this.incomplete(); return 0 }
    const alias = this.aliases.size + 1
    this.aliases.set(key, alias)
    return alias
  }

  record(event: TraceEvent, at: number, values: TraceValues) {
    if (!this.active) return
    if (this.attempted === Number.MAX_SAFE_INTEGER) { this.active = false; return }
    this.attempted++
    if (!events.has(event) || !Number.isSafeInteger(at) || at < 0 || Object.keys(values).length > 16
      || Object.entries(values).some(([key, value]) => !fields.has(key)
        || (enumFields.has(key) ? typeof value !== 'string' || !enums.has(value)
          : key === 'success' ? typeof value !== 'boolean'
            : value === null ? !['final', 'timestamp'].includes(key)
              : typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0 && key !== 'offset'))) {
      this.rejected++; return
    }
    // Copy primitives now; callers cannot mutate retained evidence later.
    const record: TraceRecord = { schema: 1, ordinal: this.attempted, event, at, values: { ...values } }
    // ASCII-only fields/enums make string length the exact UTF-8 byte count.
    const size = JSON.stringify(record).length + 1
    if (size > TRACE_RECORD_BYTES) { this.rejected++; return }
    if (this.sink) {
      this.sink(record, this.rejected)
    } else {
      if (this.records.length >= TRACE_RECORD_LIMIT || this.bytes + size > TRACE_BYTE_LIMIT) {
        this.dropped++; return
      }
      this.records.push(record); this.bytes += size
    }
    this.written++
  }

  close(at: number) {
    if (!this.active) return
    this.record('trace_end', at, {})
    this.sink = undefined
    this.active = false; this.closed = true
  }

  status() {
    return { enabled: this.active, segment: this.segment, identity: this.identity ? { ...this.identity } : null,
      clock: 'browser_elapsed_sample_ms', identities: this.aliases.size, identityLimit: TRACE_IDENTITY_LIMIT, attempted: this.attempted, written: this.written,
      dropped: this.dropped, rejected: this.rejected, bytes: this.bytes, closed: this.closed,
      complete: this.segment !== null && this.closed && !this.dropped && !this.rejected
        && this.written === this.attempted }
  }

  snapshot() { return { status: this.status(), records: this.records.map(r => ({ ...r, values: { ...r.values } })) } }
}
