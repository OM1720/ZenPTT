// Batches opt-in diagnostics in memory and pauses HTTP uploads during voice activity.
import type { TraceRecord } from './debugTrace'
import { DiagnosticJournal } from './diagnosticJournal'

export const DIAGNOSTIC_BUFFER_BYTES = 4 * 1024 * 1024
export const DIAGNOSTIC_BATCH_BYTES = 16 * 1024
export const DIAGNOSTIC_IDLE_MS = 3000
const DIAGNOSTIC_UPLOAD_TIMEOUT_MS = 10000
const encoder = new TextEncoder()
const events = new Set(['session_started', 'user_action', 'state_changed', 'transmission_started',
  'transmission_finished', 'playback_started', 'playback_finished', 'recovery_started',
  'recovery_finished', 'error', 'device_changed', 'permission_result', 'ux'])
const codes = new Set(['connect', 'disconnect', 'ptt_press', 'ptt_release', 'microphone', 'playback',
  'offline', 'connecting', 'connected', 'reconnecting', 'error', 'idle', 'requesting', 'transmitting',
  'ending', 'off', 'preparing', 'ready', 'accepted', 'rejected', 'interrupted', 'failed', 'blocked',
  'granted', 'denied', 'phone', 'headset', 'bluetooth', 'unknown', 'network', 'timeout', 'queue_full',
  'handler', 'encoder', 'protocol', 'recovery', 'settings', 'power',
  'screen', 'keyboard', 'hardware', 'accessibility', 'history', 'automatic',
  'invalid_channel', 'invalid_settings', 'notifications', 'nearby_devices', 'local_network', 'service_unavailable',
  'ptt', 'busy', 'waiting', 'granted_floor', 'capture_started', 'playing',
  'released_early', 'system_cancel', 'confirmed', 'unconfirmed', 'unavailable', 'audio_retry',
  'audio_preparation', 'audio_output', 'notice', 'route_change', 'diagnostic_storage', 'failed_to_start',
  'connection_ready', 'audio_ready', 'new_attempt', 'released', 'route_lost', 'page_hidden',
  'input_cancel', 'session_closed', 'permission', 'displayed'])
const numeric = new Set(['stream', 'count', 'rttMs', 'grantMs', 'lostFrames', 'queueFrames',
  'queueBytes', 'durationMs', 'frames', 'retries', 'participants', 'retainedPackets', 'attempt'])
type Values = Record<string, string | number | boolean>
interface Entry { seq: number; json: string; bytes: number }
interface Packet { id: string; body: string; bytes: number }
interface Checkpoint {
  collectionId: string
  session: string
  createdAt: number
  seq: number
  attempt: number
  lastOffsetMs: number
  dropped: number
  queue: Entry[]
  priorityQueue: Entry[]
  packet: Packet | null
}

export function supportTracePriority(event: TraceRecord['event'], { action, kind, reason }: TraceRecord['values']) {
  switch (event) {
    case 'audio':
      if (kind === 'captured' || kind === 'transferred' || kind === 'played') return 'omit'
      break
    case 'custody':
      if (action === 'reserve' || action === 'store' || action === 'transfer' || action === 'consume') return 'omit'
      break
    case 'producer':
      if (action === 'enqueue') return 'omit'
      break
    case 'group':
      if (action === 'select') return 'omit'
      break
    case 'ack':
      if (action === 'receive') return 'omit'
      break
    case 'clock':
      if (action === 'receive') return 'omit'
      if (action === 'invalid' || action === 'refuse') return 'priority'
      break
    case 'send':
      if (action === 'return' || kind === 'ping' || kind === 'media' || kind === 'control') return 'omit'
      if (kind === 'resume' || kind === 'join' || kind === 'join_echo') return 'priority'
      break
    case 'transport':
      if (kind === 'pong' || kind === 'uplink_ack' || kind === 'channel_state') return 'omit'
      if (action === 'retry' || action === 'close' || action === 'throw' || action === 'refuse'
        || kind === 'resume' || kind === 'resume_rejected' || kind === 'join' || kind === 'join_echo'
        || reason === 'not_joined') return 'priority'
      break
  }
  return 'normal'
}

export class Diagnostics {
  enabled = false
  private queue: Entry[] = []
  private priorityQueue: Entry[] = []
  private queuedBytes = 0
  private packet: Packet | null = null
  private activePacket: Packet | null = null
  private session = ''
  private origin = 0
  private createdAt = 0
  private seq = 0
  private attempt = 0
  private lastOffsetMs = 0
  private dropped = 0
  private generation = 0
  private busy = false
  private idleSince = 0
  private batchReadyAt = 0
  private retryAt = 0
  private failures = 0
  private suspended = false
  private controller: AbortController | null = null
  private timer?: ReturnType<typeof setTimeout>
  private lastKey = ''
  private lastAt = 0
  private collectionId?: string
  private requestedCollection?: string
  private journal = typeof indexedDB !== 'undefined' && typeof navigator !== 'undefined' && navigator.locks
    ? new DiagnosticJournal<Checkpoint>() : undefined
  private journalRelease?: () => void
  private journalTimer?: ReturnType<typeof setTimeout>
  private policyGeneration = 0

  constructor(private readonly url: string, private readonly version: string,
    private readonly changed: () => void = () => {}, private readonly now = () => performance.now(),
    private readonly request: typeof fetch = (...args) => fetch(...args),
    private readonly checkExpiry: () => void = () => {}) {}

  get pending() { return this.packet !== null || this.queue.length > 0 || this.priorityQueue.length > 0 }
  get sessionId() { return this.enabled ? this.session : null }
  get bytes() { return this.queuedBytes + (this.packet?.bytes ?? 0)
    + (this.activePacket !== this.packet ? this.activePacket?.bytes ?? 0 : 0) }

  nextAttempt() { return ++this.attempt }

  setEnabled(enabled: boolean, collectionId?: string, confirmed = false) {
    if (enabled && collectionId && this.requestedCollection === collectionId) return
    const policy = ++this.policyGeneration
    this.requestedCollection = enabled ? collectionId : undefined
    if (this.collectionId) {
      clearTimeout(this.journalTimer)
      this.journalTimer = undefined
      const release = this.journalRelease
      this.journalRelease = undefined
      const pending = confirmed ? this.journal?.remove(this.session) : this.checkpoint(!!release)
      void pending?.catch(() => {}).finally(() => release?.())
      this.collectionId = undefined
      this.changeEnabled(false)
    }
    if (!enabled) {
      this.changeEnabled(false)
      if (confirmed) void this.journal?.clearClosed().catch(() => {})
      return
    }
    if (!collectionId) { this.changeEnabled(true); return }
    this.changeEnabled(false)
    const session = crypto.randomUUID()
    const restore = async () => {
      const owned = await this.journal?.claim(collectionId, session, () => policy === this.policyGeneration)
      if (policy !== this.policyGeneration) { owned?.release(); return }
      this.collectionId = collectionId
      this.journalRelease = owned?.release
      this.changeEnabled(true, owned?.checkpoint, session)
      if (!owned) this.record('error', { reason: 'diagnostic_storage' })
      void this.journal?.clearClosed(collectionId).catch(() => {})
    }
    void restore().catch(() => {
      if (policy !== this.policyGeneration) return
      this.collectionId = collectionId
      this.changeEnabled(true, undefined, session)
      this.record('error', { reason: 'diagnostic_storage' })
    })
  }

  private checkpoint(owned = !!this.journalRelease) {
    if (!this.collectionId || !owned) return
    return this.journal?.save({ collectionId: this.collectionId, session: this.session,
      createdAt: this.createdAt, seq: this.seq, attempt: this.attempt, lastOffsetMs: this.lastOffsetMs, dropped: this.dropped,
      queue: this.queue.slice(), priorityQueue: this.priorityQueue.slice(), packet: this.packet })
  }

  private scheduleCheckpoint() {
    if (!this.journalRelease || this.journalTimer !== undefined) return
    this.journalTimer = setTimeout(() => {
      this.journalTimer = undefined
      void this.checkpoint()?.catch(() => { this.dropped++; this.changed() })
    }, 100)
  }

  private changeEnabled(enabled: boolean, restored?: Checkpoint, session = crypto.randomUUID()) {
    if (enabled === this.enabled) return
    this.generation++
    this.controller?.abort()
    clearTimeout(this.timer)
    this.queue = []; this.priorityQueue = []; this.queuedBytes = 0; this.packet = null
    this.enabled = enabled
    this.failures = 0; this.retryAt = 0; this.batchReadyAt = 0; this.suspended = false
    this.lastKey = ''; this.seq = 0; this.lastOffsetMs = 0; this.dropped = 0
    if (enabled) {
      this.session = restored?.session ?? session
      this.lastOffsetMs = restored?.lastOffsetMs ?? 0
      this.origin = this.now() - this.lastOffsetMs
      this.createdAt = restored?.createdAt ?? Date.now()
      this.idleSince = this.now()
      if (restored) {
        this.seq = restored.seq; this.dropped = restored.dropped; this.attempt = Math.max(this.attempt, restored.attempt)
        this.queue = restored.queue; this.priorityQueue = restored.priorityQueue; this.packet = restored.packet
        this.queuedBytes = [...this.queue, ...this.priorityQueue].reduce((sum, entry) => sum + entry.bytes, 0)
        this.schedule()
      } else this.record('session_started')
    }
    this.changed()
  }

  voiceBusy(busy: boolean) {
    if (busy === this.busy) return
    this.busy = busy
    if (busy) { clearTimeout(this.timer); this.controller?.abort() }
    else { this.idleSince = this.now(); this.schedule() }
  }

  record(event: string, values: Values = {}) {
    if (this.enabled) this.checkExpiry()
    if (!this.enabled || !events.has(event) || Object.keys(values).length > 16) return
    for (const [key, value] of Object.entries(values)) {
      if (['action', 'state', 'result', 'reason', 'route', 'source', 'previousRoute'].includes(key)) {
        if (typeof value !== 'string' || !codes.has(value)) return
      } else if (numeric.has(key)) {
        if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) return
      } else if (['receiving', 'playbackBlocked', 'available'].includes(key)) {
        if (typeof value !== 'boolean') return
      } else return
    }
    const offsetMs = Math.max(0, Math.floor(this.now() - this.origin))
    const key = JSON.stringify([event, values])
    // Bound repeated errors without losing distinct state transitions.
    if (event === 'error') {
      if (key === this.lastKey && offsetMs - this.lastAt < 1000) { this.dropped++; return }
      this.lastKey = key; this.lastAt = offsetMs
    }
    this.enqueue(offsetMs, { event, values }, event === 'ux')
  }

  recordTrace(sessionId: string, trace: TraceRecord, rejected: number) {
    this.checkExpiry()
    if (sessionId !== this.sessionId) return
    const priority = supportTracePriority(trace.event, trace.values)
    if (priority === 'omit') return
    const now = this.now()
    // Batch new trace events without delaying packets already queued for delivery.
    if (!this.pending) this.batchReadyAt = now + DIAGNOSTIC_IDLE_MS
    this.enqueue(Math.max(0, Math.floor(now - this.origin)), { event: 'web_trace', trace, rejected }, priority === 'priority')
  }

  private enqueue(offsetMs: number, event: object, priority = false) {
    const wasPending = this.pending
    const seq = this.seq++
    // A clock failure is itself diagnostic evidence. Keep the report ordered.
    if (Number.isSafeInteger(offsetMs)) this.lastOffsetMs = Math.max(this.lastOffsetMs, offsetMs)
    const json = JSON.stringify({ seq, offsetMs: this.lastOffsetMs, ...event })
    const entry = { seq, json, bytes: encoder.encode(json).length }
    const queue = priority ? this.priorityQueue : this.queue
    queue.push(entry); this.queuedBytes += entry.bytes
    this.trim()
    this.scheduleCheckpoint()
    if (!wasPending) { this.changed(); this.schedule() }
  }

  snapshot() {
    return { enabled: this.enabled, pending: this.pending, droppedEvents: this.dropped,
      sessionId: this.sessionId, createdAtMs: this.enabled ? this.createdAt : null,
      inFlight: this.packet ? JSON.parse(this.packet.body) as unknown : null,
      events: [...this.queue, ...this.priorityQueue].sort((a, b) => a.seq - b.seq)
        .map(entry => JSON.parse(entry.json) as unknown) }
  }

  private trim() {
    while (this.bytes > DIAGNOSTIC_BUFFER_BYTES) {
      const entry = this.queue.shift() ?? this.priorityQueue.shift()
      if (!entry) break
      this.queuedBytes -= entry.bytes; this.dropped++
    }
  }

  private prepare(): Packet | null {
    if (this.packet) return this.packet
    if (!this.pending) return null
    const id = crypto.randomUUID()
    const header = JSON.stringify({ schemaVersion: 2, sessionId: this.session, batchId: id,
      platform: 'web', appVersion: typeof this.version === 'string' && /^[A-Za-z0-9.+_-]{1,40}$/.test(this.version) ? this.version : 'unknown',
      createdAtMs: this.createdAt, droppedEvents: this.dropped, collectionId: this.collectionId }).slice(0, -1) + ',"events":['
    let size = encoder.encode(header).length + 2
    const selected: Entry[] = []
    for (const queue of [this.priorityQueue, this.queue]) {
      while (queue.length && selected.length < 256) {
        const entry = queue[0]!
        const extra = entry.bytes + (selected.length ? 1 : 0)
        if (size + extra > DIAGNOSTIC_BATCH_BYTES) break
        selected.push(entry); size += extra
        queue.shift(); this.queuedBytes -= entry.bytes
      }
    }
    selected.sort((a, b) => a.seq - b.seq)
    this.packet = { id, body: header + selected.map(entry => entry.json).join(',') + ']}', bytes: size }
    this.trim()
    return this.packet
  }

  private schedule() {
    clearTimeout(this.timer)
    if (!this.enabled || this.busy || this.suspended || this.controller || !this.pending) return
    const delay = Math.max(0, this.uploadAt() - this.now())
    this.timer = setTimeout(() => { void this.upload() }, delay)
  }

  private async upload() {
    this.checkExpiry()
    if (!this.enabled || this.busy || this.suspended || this.controller) return
    if (this.now() < this.uploadAt()) { this.schedule(); return }
    const packet = this.prepare()
    if (!packet) return
    const generation = this.generation
    this.activePacket = packet
    const controller = new AbortController()
    this.controller = controller
    let timedOut = false
    const timeout = setTimeout(() => { timedOut = true; controller.abort() }, DIAGNOSTIC_UPLOAD_TIMEOUT_MS)
    try {
      await this.checkpoint()?.catch(() => { this.dropped++; this.changed() })
      if (generation !== this.generation || controller.signal.aborted) return
      const response = await this.request(this.url, { method: 'POST', body: packet.body,
        headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
        redirect: 'error', credentials: 'omit', cache: 'no-store' })
      if (generation !== this.generation || controller.signal.aborted) return
      if (response.ok) {
        let receipt: unknown
        try { receipt = await response.json() } catch (error) {
          // A complete non-JSON response is a protocol error, not a network retry.
          if (!(error instanceof SyntaxError)) throw error
        }
        if (generation !== this.generation || controller.signal.aborted) return
        if (typeof receipt !== 'object' || receipt === null || !('report_id' in receipt) || receipt.report_id !== packet.id) {
          this.suspended = true
        } else { this.packet = null; this.failures = 0; this.retryAt = 0; this.scheduleCheckpoint() }
      } else if (response.status === 429 || response.status >= 500) {
        const retry = response.headers.get('Retry-After')
        const seconds = retry === null ? 0 : Number(retry)
        const wait = Number.isFinite(seconds) ? Math.max(0, seconds * 1000) : Math.max(0, Date.parse(retry!) - Date.now())
        this.retry(Number.isFinite(wait) ? wait : 0)
      } else this.suspended = true
    } catch {
      if (generation === this.generation && (!controller.signal.aborted || timedOut)) this.retry(0)
    } finally {
      clearTimeout(timeout)
      if (this.activePacket === packet) this.activePacket = null
      this.controller = null
      this.changed(); this.schedule()
    }
  }

  private uploadAt() {
    return Math.max(this.idleSince + DIAGNOSTIC_IDLE_MS, this.retryAt, this.batchReadyAt)
  }

  private retry(minimum: number) {
    this.retryAt = this.now() + Math.max(minimum, Math.min(60000, 1000 * 2 ** Math.min(this.failures++, 6)) + Math.random() * 250)
  }
}
