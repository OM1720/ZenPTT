// Owns one v5 session, grant-gated PTT, transport recovery, deadlines, and immutable UI snapshots.
// Coordinates retained uplink/receive buffers with ClientAudio while fencing obsolete sockets.
import {
  decodeMedia, ECHO_CHANNEL, encodeControl, ERROR_MESSAGES, MAX_BURST_INDEX, MAX_MESSAGE_BYTES,
  normalizeChannel, parseControl, ProtocolError, SUBPROTOCOL, DEFAULT_AUDIO_POLICY, safeTime,
} from './protocol'
import type { AudioPolicy, ClientControl, MediaEnvelope, ServerControl } from './protocol'
import { audioErrorMessage, BrowserAudio } from './audio/BrowserAudio'
import type { AudioEvents, ClientAudio } from './audio/messages'
import { UplinkBuffer } from './recovery'
import { BrowserElapsedClock, ClockInvalid, HeartbeatState, PongTimeout } from './HeartbeatState'
import type { ReceiveFailure } from './ReceiveBuffer'
import { IntakeRefused, ReceiveBuffer } from './ReceiveBuffer'
import { receiveQuality, uplinkQuality } from './haloSpec'
import type { Quality } from './haloSpec'
import { FRAME_DURATION_MS, MAX_BURST_FRAMES } from './mediaLimits'
import { Diagnostics } from './diagnostics'
import { DiagnosticPolicy } from './diagnosticPolicy'
import { DebugTrace } from './debugTrace'
import type { TraceEvent, TraceIdentity, TraceSink, TraceValues } from './debugTrace'

const OPEN_TIMEOUT_MS = 10000
const SNAPSHOT_TIMEOUT_MS = 5000
const PTT_ATTEMPT_MS = 5000
const SETTINGS_PING_TIMEOUT_MS = 5000
const DISCONNECT_TIMEOUT_MS = 1000
const MAX_QUEUED_BYTES = 8192
const CAPTURE_STOP_TIMEOUT_MS = 1000
const BURST_END_RETRY_MS = 1000
const RECONNECT_DELAYS_MS = [0, 250, 500, 1000, 2000, 5000]
const MONITOR_INTERVAL_MS = 50
const PRE_PONG_CLOCK_TOLERANCE_MS = 2
const TRACE_CLOSE_TIMEOUT_MS = 500
const MAX_CANCELED_REQUESTS = 16
const RECOVERY_MESSAGES = {
  clock: 'Clock continuity changed. Release PTT before talking.',
  lifecycle: 'Clock continuity changed. Release PTT before talking.',
  audio_discontinuity: 'Clock continuity changed. Release PTT before talking.',
  capture_clock: 'Clock continuity changed. Release PTT before talking.',
  pong_timeout: 'The server stopped responding.',
  queue_full: 'Receive storage is full; accepted audio is draining.',
  open_timeout: 'Connection timed out.',
  snapshot_timeout: 'The server did not confirm the channel.',
  websocket_error: 'Connection interrupted.',
  websocket_close: 'Connection interrupted.',
  resume_rejected: 'Starting a new session.',
  not_joined: 'The server no longer recognizes this connection.',
  invalid: 'Invalid server state. Reconnecting.',
  capacity: 'Connection is congested.',
  send_failed: 'Unable to send to the server.',
} as const
type RecoveryReason = keyof typeof RECOVERY_MESSAGES

export interface ClientState {
  readonly receiveFailure?: ReceiveFailure
  readonly status: 'offline' | 'connecting' | 'connected' | 'reconnecting' | 'error'
  readonly channel: string | null
  readonly participantCount: bigint | null
  readonly remoteTransmitting: boolean
  readonly error: string | null
  readonly pttAvailable: boolean
  readonly audio: 'off' | 'preparing' | 'ready'
  readonly audioError: string | null
  readonly ptt: 'idle' | 'requesting' | 'transmitting' | 'ending'
  readonly receiving: boolean
  readonly quality: Quality
  readonly pttError: boolean
  readonly rttMs: number | null
  readonly grantMs: number | null
  readonly lostFrames: number
  readonly playbackBlocked: boolean
  readonly diagnosticsEnabled: boolean
  readonly diagnosticsPending: boolean
}

type SocketFactory = (url: string, protocol: string) => WebSocket
interface Transport {
  socket: WebSocket
  channel: string
  joined: boolean
  revision: bigint
  heart: HeartbeatState
  joinSent: boolean
  deadline: ReturnType<typeof setTimeout>
  heartbeat?: ReturnType<typeof setInterval>
  wireGeneration: number
  resuming: boolean
}

interface Transmission {
  diagnosticAttempt: number
  requestId: string
  clockSample: { id: number; client_receive_ms: number }
  grant: Extract<ServerControl, { type: 'ptt_granted' }> | null
  burstId: string | null
  buffer: UplinkBuffer | null
  pressedAt: number
  capacityWarned: boolean
  captureStopped: boolean
  stopping: boolean
  interrupted: boolean
  clockInvalid: boolean
  replaying: boolean
  freshTimer?: ReturnType<typeof setTimeout>
  finalizationDeadline: number | null
  captureStopDeadline: number | null
  lastEndAt: number | null
  terminal: Extract<ServerControl, { type: 'ptt_ended' }> | null
  timer: ReturnType<typeof setTimeout>
}

function logFailure(code: string) {
  try { console.error(`[ZenPTT] ${code}`) } catch { /* Logging must not affect session cleanup. */ }
}

export function websocketUrl(pageUrl: string): string {
  const url = new URL(pageUrl)
  if (url.protocol !== 'https:' && url.protocol !== 'http:') throw new Error('Open ZenPTT over HTTPS or localhost.')
  if (url.protocol === 'http:' && !['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)) {
    throw new Error('HTTPS is required outside localhost.')
  }
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.pathname = '/ws'
  url.search = ''
  url.hash = ''
  url.username = ''
  url.password = ''
  return url.toString()
}

export class ZenPttClient {
  private state: ClientState = Object.freeze({
    status: 'offline', channel: null, participantCount: null,
    remoteTransmitting: false, error: null, pttAvailable: false,
    audio: 'off', audioError: null, ptt: 'idle', receiving: false,
    quality: 'good', pttError: false, rttMs: null, grantMs: null, lostFrames: 0, playbackBlocked: false,
    diagnosticsEnabled: false, diagnosticsPending: false,
  })
  private readonly listeners = new Set<() => void>()
  private transport: Transport | null = null
  private generation = 0
  private closing: Promise<void> = Promise.resolve()
  private readonly url: string
  private audio: ClientAudio | null = null
  private transmission: Transmission | null = null
  private readonly canceledRequests = new Set<string>()
  private receiver: ReceiveBuffer | null = null
  private listenIndex = 0
  private policy: AudioPolicy = DEFAULT_AUDIO_POLICY
  private get queueLimit() { return this.policy.max_burst_ms / FRAME_DURATION_MS }
  private get horizon() { return this.policy.audio_lifetime_ms }
  private lastRequest = 0
  private capacityBlocked = false
  private readonly clock: BrowserElapsedClock
  private readonly now: () => number
  private session: { token: string; memberId: string; incarnation: string; generation: number; highWater: number } | null = null
  private reconnectTimer?: ReturnType<typeof setTimeout>
  private monitor?: ReturnType<typeof setInterval>
  private outageAt: number | null = null
  private reconnectAttempt = 0
  private held = false
  private releaseRequired = false
  private resetNotice: string | null = null
  private microphone = ''
  private cancelPing: (() => void) | null = null
  private readonly diagnostics: Diagnostics
  readonly diagnosticPolicy: DiagnosticPolicy
  private readonly debugTrace = new DebugTrace()
  private debugClockSample = 0

  private get traceHeartbeat() {
    return this.debugTrace.enabled && !this.diagnostics.enabled
  }

  private recordDebug(event: TraceEvent, values: TraceValues, incarnation = this.session?.incarnation, burstId?: string) {
    if (this.diagnostics.enabled) this.diagnosticPolicy.checkExpiry()
    if (!this.debugTrace.enabled) return
    try {
      const lastPong = this.diagnostics.enabled && event === 'transport'
        && (values.action === 'retry' || values.action === 'close') && this.transport?.heart.latest
      if (lastPong) this.now()
      this.debugTrace.record(event, this.debugClockSample, { ...values,
        ...(lastPong ? { timestamp: lastPong.client_receive_ms, rtt: lastPong.rtt } : {}),
        ...(incarnation ? { epoch: this.debugTrace.alias('incarnation', incarnation) } : {}),
        ...(burstId ? { stream: this.debugTrace.alias('burst', burstId) } : {}),
      })
    } catch { this.debugTrace.incomplete() }
  }
  private debugOrdinal = 0
  private debugSourcesExpected = 0
  private debugSourcesClosed = 0
  private audioGeneration = 0
  private debugFailedAudioGeneration: number | null = null
  private debugClosing: Promise<void> | null = null
  private diagnosticTraceChange: Promise<void> | null = null

  async setDebugTraceEnabled(enabled: boolean, identity?: TraceIdentity) {
    if (this.diagnosticTraceChange) await this.diagnosticTraceChange
    if (this.diagnostics.enabled) throw new Error('Debug trace is owned by support collection')
    await this.configureDebugTrace(enabled, identity)
  }

  private async configureDebugTrace(enabled: boolean, identity?: TraceIdentity, sink?: TraceSink) {
    if (this.debugClosing) await this.debugClosing
    if (enabled) {
      if (this.debugTrace.enabled) return
      const audioFailed = this.audio !== null && this.debugFailedAudioGeneration === this.audioGeneration
      if (audioFailed && !sink) throw new Error('Reconnect audio before starting another trace')
      this.debugOrdinal = 0
      this.debugSourcesExpected = this.debugSourcesClosed = 0
      this.debugTrace.enable(identity ?? { run: crypto.randomUUID(), source: 'unknown',
        method: 'unknown', build: import.meta.env.VITE_WEB_BUILD?.replaceAll(':', '') ?? 'unknown' }, sink)
      this.receiver?.setDebugTrace((values, incarnation, burstId) => this.recordDebug('custody', values, incarnation, burstId))
      if (audioFailed) { this.debugTrace.incomplete(); return }
      if (this.audio?.setDebugTrace) this.debugSourcesExpected++
      try { await this.audio?.setDebugTrace?.(this.debugTrace.status().segment) }
      catch { this.debugTrace.incomplete() }
    } else if (this.debugTrace.enabled) {
      this.debugClosing = (async () => {
        let timer: ReturnType<typeof setTimeout> | undefined
        try {
          await Promise.race([this.audio?.setDebugTrace?.(null), new Promise<never>((_, reject) => {
            timer = setTimeout(() => reject(new Error('Trace closure timeout')), TRACE_CLOSE_TIMEOUT_MS)
          })])
        } catch { this.debugTrace.incomplete() }
        finally {
          clearTimeout(timer)
          if (this.debugSourcesExpected !== this.debugSourcesClosed) {
            this.debugTrace.incomplete()
            this.debugFailedAudioGeneration = this.audioGeneration
          }
          this.receiver?.setDebugTrace()
          this.debugTrace.close(this.debugClockSample)
        }
      })()
      await this.debugClosing
      this.debugClosing = null
    }
  }

  debugTraceStatus() { return this.debugTrace.status() }
  debugTraceSnapshot() { return this.debugTrace.snapshot() }

  constructor(pageUrl: string, private readonly createSocket: SocketFactory = (url, protocol) => new WebSocket(url, protocol),
    private readonly createAudio: (events: AudioEvents) => ClientAudio = events => new BrowserAudio(events),
    now: () => number = () => performance.now(), wall: () => number = () => Date.now()) {
    this.now = () => {
      const value = Math.floor(now())
      if (Number.isSafeInteger(value) && value >= 0) this.debugClockSample = value
      return value
    }
    this.clock = new BrowserElapsedClock(this.now, wall)
    this.url = websocketUrl(pageUrl)
    this.diagnosticPolicy = new DiagnosticPolicy(new URL('/diagnostics/policy', pageUrl).toString(),
      (enabled, collectionId, confirmed) => this.setDiagnosticsEnabled(enabled, collectionId, confirmed), wall)
    this.diagnostics = new Diagnostics(new URL('/diagnostics', pageUrl).toString(), import.meta.env.VITE_WEB_BUILD?.replaceAll(':', '') ?? 'unknown',
      () => this.publishDiagnosticState(), this.now, undefined, () => this.diagnosticPolicy.checkExpiry())
  }

  getState = (): ClientState => this.state

  private lifecycle = (event: Event) => {
    this.invalidateClock('lifecycle', event.type)
  }

  invalidateClock(reason: 'clock' | 'lifecycle' | 'audio_discontinuity' | 'capture_clock' = 'clock', kind?: string,
    details?: TraceValues) {
    if (this.debugTrace.enabled) this.recordDebug('clock', {
      action: 'invalid', reason, ...(kind ? { kind } : {}),
      ...(this.transport ? { generation: this.transport.wireGeneration } : {}), ...details,
    })
    this.clock.reset()
    const tx = this.transmission
    if (tx) {
      tx.interrupted = true
      tx.clockInvalid = true
      this.releaseRequired = this.held
      this.finishCapture()
    }
    const transport = this.transport
    if (transport) this.recover(transport, reason)
  }

  private checkClock(): boolean {
    const limit = this.transmission?.grant?.clock_error_ms ?? this.transport?.heart.latest?.error
      ?? PRE_PONG_CLOCK_TOLERANCE_MS
    try {
      this.clock.read(limit)
      return true
    } catch (error) {
      const failure = error instanceof ClockInvalid ? error : undefined
      // A one-tick sampling race leaves the previous valid baseline intact.
      if (failure?.kind === 'clock_unstable' && failure.offset === 1 && !this.held && !this.voiceActive) return true
      this.invalidateClock('clock', failure?.kind, this.debugTrace.enabled ? {
        limit,
        ...(failure?.offset === undefined ? {} : { offset: failure.offset }),
      } : undefined)
      return false
    }
  }

  private heartbeat(transport: Transport) {
    if (transport !== this.transport) return
    try {
      const ping = transport.heart.due(this.now())
      if (ping) this.send(transport, ping)
      clearTimeout(transport.heartbeat)
      if (this.transport === transport) transport.heartbeat = setTimeout(() => {
        if (this.transport === transport && this.checkClock()) this.heartbeat(transport)
      }, Math.max(0, transport.heart.wakeAt - this.now()))
    } catch (error) {
      this.recover(transport, 'pong_timeout', undefined, error instanceof PongTimeout ? error : undefined)
    }
  }

  private limitProducer(tx: Transmission) {
    if (this.transmission !== tx || !tx.grant || tx.stopping) return
    clearTimeout(tx.timer)
    const remaining = Math.min(tx.grant.lease_expires_at_ms, tx.grant.burst_deadline_ms) - tx.grant.clock_offset_ms - this.now()
    this.audio?.limitCapture(tx.requestId, Math.max(0, remaining + 1))
    tx.timer = setTimeout(() => {
      if (this.transmission !== tx || !this.checkClock()) return
      if (this.now() + tx.grant!.clock_offset_ms > Math.min(tx.grant!.lease_expires_at_ms, tx.grant!.burst_deadline_ms)) {
        this.interruptCapture('Transmission lease ended. Release PTT.')
      } else this.limitProducer(tx)
    }, Math.max(0, remaining + 1))
  }

  private pauseIntake(transport: Transport) {
    this.capacityBlocked = true
    this.recover(transport, 'queue_full')
    this.publish({ status: 'reconnecting', error: 'Receive storage is full; accepted audio is draining.' })
  }

  private capacityReturned() {
    if (!this.capacityBlocked || !this.receiver?.reserveIntake()) return
    this.capacityBlocked = false
    this.scheduleReconnect('Receive capacity restored.')
  }

  private drainCleanup() {
    if (this.receiver?.pending || !['offline', 'error'].includes(this.state.status)) return
    if (this.debugTrace.enabled) this.recordDebug('shutdown', { action: 'complete', used: this.receiver?.outstandingFrames ?? 0 })
    const audio = this.audio
    this.audio = null
    this.receiver = null
    audio?.dispose()
    this.publish({ audio: 'off', receiving: false })
  }

  setDiagnosticsEnabled(enabled: boolean, collectionId?: string, confirmed = false) {
    this.diagnostics.setEnabled(enabled, collectionId, confirmed)
  }

  private diagnosticTraceSession: string | null = null

  private syncDiagnosticTrace() {
    const sessionId = this.diagnostics.sessionId
    if (this.diagnosticTraceSession === sessionId) return
    this.diagnosticTraceSession = sessionId
    const change = (this.diagnosticTraceChange ?? Promise.resolve()).then(async () => {
      if (sessionId !== this.diagnostics.sessionId) return
      await this.configureDebugTrace(false)
      if (sessionId && sessionId === this.diagnostics.sessionId) {
        await this.configureDebugTrace(true, undefined,
          (trace, rejected) => this.diagnostics.recordTrace(sessionId, trace, rejected))
      }
    }).catch(() => logFailure('diagnostic_trace_failed')).finally(() => {
      if (this.diagnosticTraceChange === change) this.diagnosticTraceChange = null
    })
    this.diagnosticTraceChange = change
    if (sessionId) {
      this.diagnostics.record('state_changed', { state: this.state.status })
      this.diagnostics.record('state_changed', { state: this.state.audio })
      this.diagnostics.record('state_changed', { state: this.state.ptt, receiving: this.state.receiving })
    }
  }

  diagnosticSnapshot() { return this.diagnostics.snapshot() }

  private publishDiagnosticState() {
    this.syncDiagnosticTrace()
    this.state = Object.freeze({ ...this.state, diagnosticsEnabled: this.diagnostics.enabled,
      diagnosticsPending: this.diagnostics.pending })
    for (const listener of this.listeners) { try { listener() } catch { /* Isolated UI listener. */ } }
  }

  private updateDiagnosticVoice() {
    this.diagnostics.voiceBusy(this.voiceActive)
  }

  private get voiceActive() {
    return this.transmission !== null || this.state.ptt !== 'idle'
      || this.state.receiving || this.state.remoteTransmitting || this.state.audio === 'preparing'
      || (this.receiver?.pending ?? false)
  }

  async selectMicrophone(deviceId: string): Promise<void> {
    this.diagnostics.record('user_action', { action: 'microphone' })
    if (this.transmission || this.state.audio === 'preparing') throw new Error('Wait until audio is ready and PTT has finished.')
    if (deviceId.length > 512) throw new Error('Invalid microphone selection.')
    try { await this.audio?.changeMicrophone(deviceId) } catch (error) {
      this.diagnostics.record('error', { reason: 'microphone', result: 'failed' })
      throw new Error(audioErrorMessage(error), { cause: error })
    }
    this.microphone = deviceId
    this.diagnostics.record('device_changed', { reason: 'microphone', result: 'accepted' })
  }

  // An unjoined, short-lived probe also works from Settings while disconnected.
  ping(): Promise<number> {
    this.cancelPing?.()
    return new Promise((resolve, reject) => {
      let started = this.now()
      const socket = this.createSocket(this.url, SUBPROTOCOL)
      const finish = (value?: number) => {
        clearTimeout(timer)
        socket.onopen = socket.onmessage = socket.onerror = socket.onclose = null
        this.cancelPing = null
        try { socket.close(1000) } catch { /* A failed probe has no session to leave. */ }
        if (value === undefined) reject(new Error('Ping failed. Check the server connection.'))
        else { this.publish({ rttMs: value }); resolve(value) }
      }
      const timer = setTimeout(() => finish(), SETTINGS_PING_TIMEOUT_MS)
      this.cancelPing = () => finish()
      socket.onopen = () => {
        if (socket.protocol !== SUBPROTOCOL) { finish(); return }
        started = this.now()
        try { socket.send(encodeControl({ type: 'ping', id: 0, client_send_ms: started })) } catch { finish() }
      }
      socket.onmessage = event => {
        try { const message = parseControl(event.data); if (message.type === 'pong' && message.id === 0 && message.client_send_ms === started) finish(Math.round(this.now() - started)) } catch { finish() }
      }
      socket.onerror = socket.onclose = () => finish()
    })
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener)
    return () => { this.listeners.delete(listener) }
  }

  private connectionAttempt?: number
  private recoveryAttempt?: number
  private playbackObserved = false
  private playbackInterrupted = false

  private ux(action: string, state: string, fields: Record<string, string | number> = {}) {
    this.diagnostics.record('ux', { action, state, ...fields })
  }

  beginConnectionAttempt(source: string) {
    const attempt = this.diagnostics.nextAttempt()
    this.ux('connect', 'new_attempt', { attempt, source })
    return attempt
  }

  connectionInputRejected(attempt: number) {
    this.ux('connect', 'displayed', { attempt, result: 'rejected', reason: 'invalid_channel' })
  }

  connect(channel: string, attempt = this.beginConnectionAttempt('screen')): void {
    this.diagnostics.record('user_action', { action: 'connect' })
    const normalized = normalizeChannel(channel)
    if (this.state.channel === normalized && ['connecting', 'connected', 'reconnecting'].includes(this.state.status)) {
      this.ux('connect', this.state.pttAvailable ? 'ready' : 'waiting', { attempt })
      return
    }
    const generation = ++this.generation
    const closing = this.closeTransport()
    this.connectionAttempt = attempt
    this.clock.reset()
    for (const event of ['freeze', 'resume', 'visibilitychange']) globalThis.document?.addEventListener(event, this.lifecycle)
    for (const event of ['pagehide', 'pageshow']) globalThis.addEventListener?.(event, this.lifecycle)
    this.monitor = setInterval(() => this.tick(), MONITOR_INTERVAL_MS)
    this.publish({ status: 'connecting', channel: normalized, participantCount: null, remoteTransmitting: false, error: null })
    void closing.then(() => {
      if (generation === this.generation) this.open(normalized)
    })
  }

  disconnect(): Promise<void> {
    this.diagnostics.record('user_action', { action: 'disconnect' })
    ++this.generation
    const closing = this.closeTransport()
    this.publish({ status: 'offline', participantCount: null, remoteTransmitting: false, error: null })
    return closing
  }

  async enableAudio(retry = false): Promise<void> {
    const action = retry ? 'audio_retry' : 'audio_preparation'
    const attempt = retry ? this.diagnostics.nextAttempt() : this.connectionAttempt
    const fields: Record<string, number> = attempt === undefined ? {} : { attempt }
    if (retry) this.ux(action, 'new_attempt', fields)
    // Resume retained playback from the gesture without replacing its ownership ledger.
    if (this.audio && this.state.audio === 'ready') {
      try {
        await this.audio.resumePlayback?.(this.microphone); this.publish({ audioError: null })
        if (retry) this.ux(action, 'ready', fields)
      } catch {
        this.publish({ audioError: 'Audio is unavailable. Retry audio to continue the retained queue.' })
        this.ux(action, 'displayed', { ...fields, result: 'failed', reason: 'audio_output' })
      }
      return
    }
    // Start from the Connect gesture, before the asynchronous WebSocket handshake.
    if (!['connecting', 'connected', 'reconnecting'].includes(this.state.status) || this.state.audio !== 'off') return
    const audio = this.createAudio({
      debugFailed: () => this.debugTrace.incomplete(),
      debug: (values, cursor) => {
        if (!this.debugTrace.enabled || this.audio !== audio) return
        if (values.action === 'open' && values.ordinal === 1) this.debugOrdinal = 0
        if (values.ordinal !== this.debugOrdinal + 1) this.debugTrace.incomplete()
        this.debugOrdinal = Number(values.ordinal)
        if (values.action === 'close') this.debugSourcesClosed++
        this.recordDebug('audio', values, cursor?.incarnation, cursor?.burstId)
      },
      packet: (id, packet, readyAt) => { if (this.audio === audio) this.capturePacket(id, packet, readyAt) },
      captureStarted: id => {
        const tx = this.transmission
        if (this.audio === audio && tx?.requestId === id && tx.grant && !tx.stopping && this.state.ptt === 'requesting') {
          this.ux('ptt', 'capture_started', { attempt: tx.diagnosticAttempt })
          this.publish({ ptt: 'transmitting' })
        }
      },
      captureEnded: id => { if (this.audio === audio) this.captureEnded(id) },
      captureFailed: (id, cause = 'capture') => {
        if (this.audio !== audio || this.transmission?.requestId !== id) return
        if (this.debugTrace.enabled) this.recordDebug('producer', { action: 'throw', request: Number(id), reason: cause })
        this.interruptCapture('Audio capture failed. Release PTT.')
      },
      captureExpired: id => {
        if (this.audio === audio && this.transmission?.requestId === id) this.interruptCapture(this.outageAt === null
          ? 'Transmission reached its time limit. Release PTT.'
          : 'Audio recovery time expired. Release PTT and press again after connection returns.')
      },
      playback: () => { if (this.audio === audio) this.syncReceiveState() },
      played: cursor => {
        if (this.audio !== audio) return
        if (!this.playbackObserved) {
          this.playbackObserved = true
          this.ux('playback', 'playing')
        }
        this.receiver?.played(cursor)
        this.syncReceiveState(true)
        this.drainCleanup()
      },
      transferred: cursor => { if (this.audio === audio) this.receiver?.transferred(cursor) },
      lost: (cursor, cause) => {
        if (this.audio !== audio) return
        this.playbackInterrupted = true
        this.receiver?.lost(cursor, cause)
        this.syncReceiveState()
        this.drainCleanup()
      },
      discontinuity: () => { this.publish({ audioError: 'Playback is suspended. Retry audio to continue the retained queue.' }); this.invalidateClock('audio_discontinuity') },
      quality: (lostFrames, blocked) => {
        if (this.audio === audio) this.publish({ lostFrames, playbackBlocked: blocked,
          ...(this.transmission ? {} : { quality: receiveQuality(lostFrames, blocked) }) })
      },
      error: message => { if (this.audio === audio) this.fail(message, 'audio_failed') },
    })
    this.audio = audio
    this.audioGeneration++
    if (this.debugTrace.enabled && audio.setDebugTrace) {
      this.debugSourcesExpected++
      void audio.setDebugTrace(this.debugTrace.status().segment).catch(() => this.debugTrace.incomplete())
    }
    this.publish({ audio: 'preparing', audioError: null })
    try {
      await audio.prepare(this.microphone)
      if (this.audio !== audio) { audio.dispose(); return }
      audio.setQueueLimit(this.queueLimit)
      this.receiver = new ReceiveBuffer(audio, this.queueLimit, failure => this.publish({ receiveFailure: failure }), () => this.capacityReturned())
      if (this.debugTrace.enabled) this.receiver.setDebugTrace((values, incarnation, burstId) => this.recordDebug('custody', values, incarnation, burstId))
      this.receiver.initialize(this.session?.incarnation ?? '', this.policy, { burstIndex: this.listenIndex, nextSequence: 0 })
      this.publish({ audio: 'ready' })
      this.ux(action, 'audio_ready', fields)
      this.diagnostics.record('permission_result', { result: 'granted' })
      this.listen()
    } catch (error) {
      if (this.audio !== audio) return
      this.diagnostics.record('permission_result', { result: error instanceof DOMException && error.name === 'NotAllowedError' ? 'denied' : 'failed' })
      this.ux(action, 'displayed', { ...fields, result: 'failed',
        reason: error instanceof DOMException && error.name === 'NotAllowedError' ? 'permission' : 'microphone' })
      audio.dispose()
      this.audio = null
      this.publish({ audio: 'off', audioError: audioErrorMessage(error) })
    }
  }

  pttDown(source = 'screen'): boolean {
    const pressedAt = this.now()
    if (this.debugTrace.enabled) this.recordDebug('ptt', { action: 'request' })
    this.diagnostics.record('user_action', { action: 'ptt_press' })
    const attempt = this.diagnostics.nextAttempt()
    this.ux('ptt', 'new_attempt', { attempt, source })
    if (this.held || this.releaseRequired || this.transmission?.stopping) {
      this.ux('ptt', 'unavailable', { attempt })
      return false
    }
    this.diagnostics.voiceBusy(true)
    this.held = true
    const accepted = this.requestTransmission(pressedAt, attempt)
    this.updateDiagnosticVoice()
    return accepted
  }

  private syncReceiveState(consumed = false) {
    const receiving = !!this.receiver?.pending
    if (!receiving && (this.playbackObserved || this.playbackInterrupted)) {
      this.ux('playback', this.playbackInterrupted ? 'interrupted' : 'confirmed')
      this.playbackObserved = this.playbackInterrupted = false
    }
    if (receiving === this.state.receiving) return
    if (consumed && !receiving && this.state.status === 'connected' && !this.transmission) this.audio?.cue('free')
    this.publish({ receiving })
  }

  private requestTransmission(pressedAt: number, attempt: number): boolean {
    const transport = this.transport
    if (!transport?.joined || !transport.heart.latest || !this.state.pttAvailable || this.transmission || !this.checkClock()) {
      this.ux('ptt', 'unavailable', { attempt })
      return false
    }
    if (this.state.remoteTransmitting) {
      this.audio?.cue('rejected')
      this.ux('ptt', 'displayed', { attempt, result: 'busy' })
      this.publish({ pttError: true, error: 'Channel is busy. Release and try again.' })
      return false
    }
    const requestId = String(safeTime(++this.lastRequest))
    this.transmission = {
      diagnosticAttempt: attempt,
      clockSample: { id: transport.heart.latest.id, client_receive_ms: transport.heart.latest.client_receive_ms },
      requestId, grant: null, burstId: null, buffer: null, pressedAt, capacityWarned: false,
      captureStopped: false, stopping: false, interrupted: false, clockInvalid: false,
      replaying: false, finalizationDeadline: null, captureStopDeadline: null,
      lastEndAt: null, terminal: null,
      timer: setTimeout(() => {
        if (this.transmission?.requestId === requestId) this.expirePttAttempt()
      }, Math.max(0, pressedAt + PTT_ATTEMPT_MS + 1 - this.now())),
    }
    this.publish({ ptt: 'requesting', error: null, pttError: false })
    this.ux('ptt', 'waiting', { attempt })
    return this.send(transport, { type: 'ptt_request', request_seq: Number(requestId), clock_sample: { id: transport.heart.latest!.id, client_receive_ms: transport.heart.latest!.client_receive_ms } })
  }

  private expirePttAttempt() {
    if (this.transmission) this.ux('ptt', 'displayed', { attempt: this.transmission.diagnosticAttempt, result: 'timeout' })
    this.releaseRequired = this.held
    this.finishCapture()
    this.publish({ pttError: true, error: 'Transmission request timed out. Release and try again.' })
  }

  pttUp(reason = 'released'): void {
    if (this.debugTrace.enabled) this.recordDebug('ptt', { action: 'release' })
    this.diagnostics.record('user_action', { action: 'ptt_release' })
    this.held = false
    this.releaseRequired = false
    const tx = this.transmission
    if (!tx) return
    this.ux('ptt', tx.grant ? 'released' : 'released_early', { attempt: tx.diagnosticAttempt, reason })
    this.finishCapture()
  }

  private finishCapture() {
    const tx = this.transmission
    const transport = this.transport
    if (!tx || tx.stopping) return
    clearTimeout(tx.timer)
    if (!tx.burstId) {
      this.canceledRequests.add(tx.requestId)
      if (this.canceledRequests.size > MAX_CANCELED_REQUESTS) this.canceledRequests.delete(this.canceledRequests.values().next().value!)
      this.transmission = null
      this.publish({ ptt: 'idle' })
      if (transport?.joined) this.send(transport, { type: 'ptt_cancel', request_seq: Number(tx.requestId) })
    } else {
      this.publish({ ptt: 'ending' })
      tx.stopping = true
      tx.captureStopDeadline = this.now() + CAPTURE_STOP_TIMEOUT_MS
      tx.timer = setTimeout(() => {
        if (this.transmission === tx) this.fail('Audio did not stop. Connect again.', 'capture_stop_timeout')
      }, CAPTURE_STOP_TIMEOUT_MS)
      this.audio?.stopCapture(tx.requestId)
    }
  }

  private capturePacket(requestId: string, packet: Uint8Array, readyAt = this.now()) {
    const tx = this.transmission
    if (!tx?.buffer || tx.requestId !== requestId || tx.captureStopped || tx.buffer.nextSequence >= this.queueLimit) return
    try {
      if (!this.checkClock() || tx.clockInvalid) { tx.buffer.refuseProduced(); return }
      const now = this.now()
      if (!Number.isSafeInteger(readyAt) || readyAt < 0 || !Number.isSafeInteger(now) || readyAt > now) {
        this.invalidateClock('capture_clock')
        tx.buffer.refuseProduced()
        return
      }
      tx.buffer.append(packet, readyAt)
      if (this.debugTrace.enabled) this.recordDebug('producer', { action: 'enqueue',
        request: Number(requestId), next: tx.buffer.nextSequence, ready: readyAt, timestamp: readyAt + tx.buffer.offset, bytes: packet.length })
      this.flushUplink()
      if (tx.buffer.nextSequence === this.queueLimit) this.finishCapture()
    } catch { this.fail('Audio retention limit exceeded. Connect again.', 'uplink_retention_full') }
  }

  private captureEnded(requestId: string) {
    const tx = this.transmission
    if (!tx?.buffer || tx.requestId !== requestId || !tx.stopping || tx.captureStopped) return
    if (tx.captureStopDeadline !== null && this.now() >= tx.captureStopDeadline) {
      this.fail('Audio did not stop. Connect again.', 'capture_stop_timeout')
      return
    }
    clearTimeout(tx.timer)
    tx.captureStopped = true
    tx.buffer.end()
    if (this.debugTrace.enabled) this.recordDebug('producer', { action: 'stop', request: Number(requestId), final: tx.buffer.finalSequence })
    if (!Number.isSafeInteger(this.now()) || this.now() < 0) {
      tx.interrupted = true
      this.stopTransmission()
      this.publish({ error: 'Clock continuity failed. Transmission was interrupted.' })
      return
    }
    tx.finalizationDeadline = safeTime(this.now() + this.horizon + this.policy.resume_window_ms)
    if (tx.terminal) { this.completeTransmission(tx); return }
    this.flushUplink()
  }

  private completeTransmission(tx: Transmission) {
    if (this.transmission !== tx || !tx.captureStopped || !tx.terminal) return
    const message = tx.terminal
    const localFinal = tx.buffer!.finalSequence
    const finalMismatch = message.final_next_sequence !== localFinal
    const interrupted = tx.interrupted || finalMismatch || message.result !== 'complete'
    if (interrupted && !tx.interrupted) this.audio?.cue('interrupted')
    if (!interrupted) this.audio?.cue('free')
    this.stopTransmission()
    if (interrupted) this.publish({ error: finalMismatch
      ? message.final_next_sequence !== null && message.final_next_sequence < localFinal!
        ? 'Transmission ended before all captured audio was accepted.'
        : 'Transmission frame count could not be verified.'
      : 'Transmission was interrupted. Release and press PTT again.' })
  }

  private finalizationExpired(tx: Transmission): boolean {
    if (tx.finalizationDeadline === null || this.now() <= tx.finalizationDeadline || tx.terminal) return false
    if (!tx.interrupted) this.audio?.cue('interrupted')
    tx.interrupted = true
    this.stopTransmission()
    this.publish({ error: 'Transmission completion was not confirmed. Release PTT before trying again.' })
    this.releaseRequired = this.held
    return true
  }

  private stopTransmission() {
    const tx = this.transmission
    const confirmed = tx && !tx.interrupted && tx.captureStopped && tx.terminal?.result === 'complete'
      && tx.terminal.final_next_sequence === tx.buffer?.finalSequence
    if (tx && this.debugTrace.enabled) this.recordDebug('terminal', { action: 'complete',
      request: Number(tx.requestId), final: tx.buffer?.finalSequence ?? null,
      success: !!confirmed })
    if (tx) this.diagnostics.record('transmission_finished', { frames: tx.buffer?.nextSequence ?? 0,
      result: confirmed ? 'accepted' : 'interrupted',
      ...(this.state.rttMs === null ? {} : { rttMs: Math.max(0, Math.round(this.state.rttMs)) }),
      ...(tx.grant && this.state.grantMs !== null ? { grantMs: Math.max(0, Math.round(this.state.grantMs)) } : {}) })
    if (tx?.grant) this.ux('ptt', confirmed ? 'confirmed' : tx.terminal ? 'interrupted' : 'unconfirmed',
      { attempt: tx.diagnosticAttempt })
    this.transmission = null
    if (tx) { clearTimeout(tx.timer); this.clearFreshTimer(tx); this.audio?.stopCapture(tx.requestId) }
    this.publish({ ptt: 'idle' })
  }

  private interruptCapture(message: string) {
    if (!this.transmission?.interrupted) this.audio?.cue('interrupted')
    this.releaseRequired = this.held
    if (this.transmission) {
      this.transmission.interrupted = true
    }
    this.finishCapture()
    this.publish({ error: message })
  }

  private clearFreshTimer(tx: Transmission) {
    clearTimeout(tx.freshTimer)
    tx.freshTimer = undefined
  }

  private flushUplink() {
    const tx = this.transmission, transport = this.transport
    if (!tx?.buffer || !transport?.joined) return
    if (this.finalizationExpired(tx) || tx.terminal) return
    if (tx.clockInvalid) { this.send(transport, { type: 'ptt_cancel', request_seq: Number(tx.requestId) }); return }
    if (!this.checkClock()) return
    const oldSkip = tx.buffer.pendingSkip
    tx.buffer.expire(this.now())
    if (this.debugTrace.enabled && tx.buffer.pendingSkip > oldSkip) this.recordDebug('group', { action: 'expire', next: tx.buffer.pendingSkip })
    if (this.debugTrace.enabled) this.recordDebug('group', { action: 'select', next: tx.buffer.sendCursor,
      used: tx.buffer.frames.size, resolved: tx.buffer.acknowledged, final: tx.buffer.finalSequence })
    if (tx.buffer.pendingSkip && !this.send(transport, { type: 'uplink_skip', burst_id: tx.buffer.burstId, next_sequence: tx.buffer.pendingSkip })) return
    for (let i = 0; i < 4; i++) {
      const next = tx.buffer.envelope(tx.replaying ? undefined : this.policy.group_frames)
      if (!next) break
      if (!tx.replaying && !tx.captureStopped && !next.byteFull && next.count < this.policy.group_frames) {
        const now = this.now()
        const freshDeadline = next.readyAt + (this.policy.group_frames - 1) * FRAME_DURATION_MS
        if (now < freshDeadline) {
          if (tx.freshTimer === undefined) {
            tx.freshTimer = setTimeout(() => {
              tx.freshTimer = undefined
              if (this.transmission === tx && this.transport === transport) this.flushUplink()
            }, Math.max(0, freshDeadline - now))
          }
          break
        }
      }
      if (transport.socket.bufferedAmount + next.bytes.length > MAX_QUEUED_BYTES) return
      if (this.debugTrace.enabled) this.recordDebug('group', { action: 'select',
        first: next.next - next.count, next: next.next, count: next.count, bytes: next.bytes.length, ready: next.readyAt })
      const selectedSkip = tx.buffer.pendingSkip
      if (!this.sendRaw(transport, next.bytes, () => {
        if (this.transmission !== tx || this.transport !== transport || !this.checkClock() || tx.clockInvalid) return false
        tx.buffer!.expire(this.now())
        if (tx.buffer!.pendingSkip !== selectedSkip) {
          this.send(transport, { type: 'uplink_skip', burst_id: tx.buffer!.burstId, next_sequence: tx.buffer!.pendingSkip })
          return false
        }
        return tx.buffer!.frames.has(next.next - next.count)
      })) return
      tx.buffer.sendCursor = next.next
      this.clearFreshTimer(tx)
    }
    if (tx.replaying && !tx.buffer.envelope()) tx.replaying = false
    if (tx.buffer.finalSequence !== null && !tx.buffer.envelope()
      && (tx.lastEndAt === null || this.now() - tx.lastEndAt >= BURST_END_RETRY_MS)) {
      if (this.send(transport, { type: 'burst_end', burst_id: tx.buffer.burstId, final_next_sequence: tx.buffer.finalSequence })) tx.lastEndAt = this.now()
    }
  }

  private listen(position = this.receiver?.cursor) {
    if (!this.transport?.joined || !this.receiver) return
    const cursor = position ?? this.receiver.cursor
    if (this.debugTrace.enabled) this.recordDebug('listen', { action: 'register',
      generation: this.transport.wireGeneration, burst: cursor.burstIndex, next: cursor.nextSequence })
    this.send(this.transport, { type: 'listen', burst_index: cursor.burstIndex, next_sequence: cursor.nextSequence })
  }

  private tick() {
    const now = this.now()
    if (!this.checkClock()) return
    if (this.transport && this.transport.socket.readyState === WebSocket.OPEN) this.heartbeat(this.transport)
    if (this.capacityBlocked) this.capacityReturned()
    const tx = this.transmission
    if (tx?.buffer) {
      if (this.finalizationExpired(tx)) return
      const age = tx.buffer.acknowledged < tx.buffer.nextSequence ? Math.max(0, now - (tx.buffer.frames.values().next().value?.readyAt ?? now)) : 0
      const quality = uplinkQuality(age, this.horizon)
      if (quality !== this.state.quality) this.publish({ quality })
      tx.buffer.expire(now)
      if (tx.grant && !tx.stopping && now + tx.grant.clock_offset_ms > Math.min(tx.grant.lease_expires_at_ms, tx.grant.burst_deadline_ms)) this.interruptCapture('Transmission lease ended. Release PTT.')
      this.flushUplink()

    }
  }

  private publish(changes: Partial<ClientState>) {
    const state = { ...this.state, ...changes }
    const previous = this.state
    state.pttAvailable = state.status === 'connected' && state.audio === 'ready' && !!this.transport?.heart.latest
    this.state = Object.freeze(state)
    this.updateDiagnosticVoice()
    for (const key of ['status', 'ptt', 'audio'] as const) {
      if (state[key] !== previous[key]) this.diagnostics.record('state_changed', { state: state[key] })
    }
    if (this.connectionAttempt !== undefined) {
      const attempt = this.connectionAttempt
      if (state.status === 'connected' && previous.status !== 'connected') this.ux('connect', 'connection_ready', { attempt })
      if (state.pttAvailable && !previous.pttAvailable) {
        this.ux('connect', 'ready', { attempt })
        this.connectionAttempt = undefined
      } else if (state.status === 'error' || state.status === 'offline') {
        this.ux('connect', 'failed', { attempt, reason: 'network' })
        this.connectionAttempt = undefined
      }
    }
    if (state.status === 'reconnecting' && previous.status !== 'reconnecting') {
      this.recoveryAttempt = this.diagnostics.nextAttempt()
      this.ux('recovery', 'new_attempt', { attempt: this.recoveryAttempt, source: 'automatic' })
    }
    if (this.recoveryAttempt !== undefined && (state.pttAvailable || state.status === 'error' || state.status === 'offline')) {
      this.ux('recovery', state.pttAvailable ? 'ready' : 'failed', { attempt: this.recoveryAttempt })
      this.recoveryAttempt = undefined
    }
    if (state.receiving !== previous.receiving) this.diagnostics.record(state.receiving ? 'playback_started' : 'playback_finished', { lostFrames: state.lostFrames })
    if (state.playbackBlocked !== previous.playbackBlocked) this.ux('playback', state.playbackBlocked ? 'blocked' : 'ready')
    if (state.audioError && state.audioError !== previous.audioError) this.ux('audio_retry', 'displayed', { reason: 'audio_output' })
    if (state.ptt === 'transmitting' && previous.ptt !== 'transmitting') this.diagnostics.record('transmission_started',
      state.grantMs === null ? {} : { grantMs: Math.max(0, Math.round(state.grantMs)) })
    if (state.error && state.error !== previous.error) this.diagnostics.record('error', { reason: 'unknown' })
    for (const listener of this.listeners) {
      try { listener() } catch { logFailure('state_listener_failed') }
    }
  }

  private open(channel: string) {
    const resuming = this.session !== null
    const wireGeneration = this.session ? ++this.session.generation : 1
    if (wireGeneration > MAX_BURST_INDEX) { this.fail('Session generation exhausted. Connect again.', 'generation_exhausted'); return }
    let socket: WebSocket
    try { socket = this.createSocket(this.url, SUBPROTOCOL) } catch {
      if (this.debugTrace.enabled) this.recordDebug('transport', { action: 'throw', reason: 'websocket_error', generation: wireGeneration })
      this.scheduleReconnect('Unable to open the connection.')
      return
    }
    socket.binaryType = 'arraybuffer'
    const transport: Transport = {
      socket, channel, joined: false, revision: -1n, heart: new HeartbeatState(resuming ? this.policy : DEFAULT_AUDIO_POLICY), joinSent: false,
      resuming, wireGeneration,
      deadline: setTimeout(() => this.recover(transport, 'open_timeout'), OPEN_TIMEOUT_MS),
    }
    this.transport = transport
    socket.onopen = () => {
      if (this.transport !== transport) return
      if (socket.protocol !== SUBPROTOCOL) {
        this.failCurrent(transport, 'The server does not support ZenPTT v5.', 'subprotocol_mismatch')
        return
      }
      clearTimeout(transport.deadline)
      if (this.debugTrace.enabled) this.recordDebug('transport', { action: 'open', generation: transport.wireGeneration })
      transport.deadline = setTimeout(() => this.recover(transport, 'snapshot_timeout'), SNAPSHOT_TIMEOUT_MS)
      this.heartbeat(transport)
      transport.joinSent = this.send(transport, this.session && transport.resuming
        ? { type: 'resume', resume_token: this.session.token, generation: transport.wireGeneration }
        : transport.channel === ECHO_CHANNEL ? { type: 'join_echo' } : { type: 'join', channel: transport.channel })
    }
    socket.onmessage = event => {
      if (this.transport !== transport || !this.checkClock()) return
      let message: ServerControl | undefined
      try {
        if (typeof event.data === 'string') {
          message = parseControl(event.data)
        } else if (event.data instanceof ArrayBuffer && transport.joined) {
          const media = decodeMedia(new Uint8Array(event.data))
          if (this.state.audio === 'ready') this.receiveMedia(media)
        } else {
          throw new ProtocolError()
        }
      } catch (error) {
        if (this.debugTrace.enabled) this.recordDebug('transport', { action: 'refuse', reason: 'invalid' })
        if (error instanceof IntakeRefused) { this.pauseIntake(transport); return }
        this.failCurrent(transport, 'Invalid server message. Connect again.', 'invalid_server_message')
        return
      }
      if (message) {
        try { this.handle(transport, message) } catch (error) {
          if (error instanceof IntakeRefused) { this.pauseIntake(transport); return }
          if (error instanceof PongTimeout) { this.recover(transport, 'pong_timeout', undefined, error); return }
          this.failCurrent(transport, 'Invalid server state. Connect again.', 'invalid_audio_state')
        }
      }
    }
    socket.onerror = () => {
      // A failed browser WebSocket can fire error before its close event.
      if (socket.readyState !== WebSocket.CLOSED) this.recover(transport, 'websocket_error')
    }
    socket.onclose = event => {
      if (this.transport !== transport) return
      if ([1002, 1008, 1009].includes(event.code)) {
        if (this.debugTrace.enabled) this.recordDebug('transport', { action: 'close', code: event.code, generation: transport.wireGeneration })
        this.failCurrent(transport, 'The server closed the session. Connect again.', 'terminal_close')
      } else if (event.code === 1006) this.recover(transport, 'websocket_error')
      else this.recover(transport, 'websocket_close', event.code)
    }
  }

  private handle(transport: Transport, message: ServerControl) {
    if (message.type === 'resume_rejected' && (!transport.joinSent || !transport.resuming || transport.joined)) {
      this.recover(transport, 'invalid')
      return
    }
    if (message.type === 'error' && message.code === 'not_joined') {
      this.recover(transport, 'not_joined')
      return
    }
    const traceReceive = message.type === 'pong' ? this.traceHeartbeat : this.debugTrace.enabled
    if (traceReceive) this.recordDebug('transport', {
      action: 'receive', kind: message.type, generation: transport.wireGeneration,
      ...(message.type === 'resume_rejected' ? { reason: message.reason } : {}),
      ...(message.type === 'pong' ? { operation: message.id } : {}),
    },
      message.type === 'snapshot' ? message.channel_incarnation_id : this.session?.incarnation)
    if (message.type === 'error') {
      const error = ERROR_MESSAGES[message.code]
      if (!transport.joined) {
        void this.disconnect()
        this.publish({ error })
      } else {
        if (this.transmission) this.pttUp()
        this.publish({ error })
      }
      return
    }
    if (message.type === 'pong') {
      const sample = transport.heart.pong(message, this.now())
      if (sample === null) return
      if (sample !== 'invalid_sample') {
        if (traceReceive) this.recordDebug('clock', { action: 'receive', generation: transport.wireGeneration,
          offset: sample.offset, error: sample.error, rtt: sample.rtt })
        this.publish({ rttMs: sample.rtt })
      } else if (this.debugTrace.enabled) {
        this.recordDebug('clock', { action: 'refuse', kind: 'pong', operation: message.id, generation: transport.wireGeneration })
      }
      this.heartbeat(transport)
      return
    }
    if (message.type === 'resume_rejected') {
      this.stopTransmission()
      this.releaseRequired = this.held
      this.canceledRequests.clear()
      this.session = null
      this.receiver?.closeUnavailable()
      this.resetNotice = 'Previous session is unavailable. Accepted audio is preserved. Release PTT before talking.'
      this.recover(transport, 'resume_rejected')
      return
    }
    if (message.type === 'snapshot') {
      if (!transport.joinSent || transport.joined || message.channel !== transport.channel || message.generation !== transport.wireGeneration
        || (!transport.resuming && message.floor?.owned)
        || (transport.resuming && (message.member_id !== this.session?.memberId || message.channel_incarnation_id !== this.session.incarnation
          || message.resume_token !== this.session.token || JSON.stringify(message.audio_policy) !== JSON.stringify(this.policy)
          || message.last_request_seq < this.session.highWater))) {
        this.failCurrent(transport, 'Invalid server session. Connect again.', 'invalid_snapshot')
        return
      }
      transport.joined = true
      this.diagnosticPolicy.refresh()
      transport.revision = message.revision
      if (message.eligible_from_index > MAX_BURST_INDEX) throw new ProtocolError()
      if (!transport.resuming) {
        this.listenIndex = Number(message.eligible_from_index)
      }
      if (message.audio_policy.max_burst_ms / FRAME_DURATION_MS > MAX_BURST_FRAMES) throw new ProtocolError()
      this.policy = message.audio_policy
      if (this.debugTrace.enabled) this.recordDebug('policy', { H: this.policy.audio_lifetime_ms, N: this.policy.group_frames,
        L0: this.policy.initial_lease_ms, L: this.policy.active_lease_ms, B: this.policy.max_burst_ms, R: this.policy.resume_window_ms }, message.channel_incarnation_id)
      transport.heart.policy = this.policy
      this.lastRequest = Math.max(this.lastRequest, message.last_request_seq)
      if (this.state.audio === 'ready') this.audio?.setQueueLimit(this.queueLimit)
      this.receiver?.setQueueLimit(this.queueLimit)
      if (!transport.resuming) this.receiver?.initialize(message.channel_incarnation_id, this.policy, { burstIndex: this.listenIndex, nextSequence: 0 })
      this.session = { token: message.resume_token, memberId: message.member_id, incarnation: message.channel_incarnation_id, generation: message.generation, highWater: message.last_request_seq }
      if (this.debugTrace.enabled && this.diagnostics.enabled) this.recordDebug('transport', {
        action: 'complete', kind: transport.resuming ? 'resume' : transport.channel === ECHO_CHANNEL ? 'join_echo' : 'join',
        generation: transport.wireGeneration,
      })
      this.outageAt = null
      this.reconnectAttempt = 0
      clearTimeout(transport.deadline)
      this.publish({
        status: 'connected', participantCount: message.participant_count,
        remoteTransmitting: message.floor !== null && !message.floor.owned, error: this.resetNotice,
      })
      this.resetNotice = null
      this.listen()
      if (this.transport !== transport) return
      for (const requestId of this.canceledRequests) {
        if (!this.send(transport, { type: 'ptt_cancel', request_seq: Number(requestId) })) return
      }
      const tx = this.transmission
      if (tx?.buffer) {
        tx.buffer.rewind()
        this.clearFreshTimer(tx)
        tx.replaying = true
        tx.lastEndAt = null
        this.now()
        if (!message.floor?.owned || message.floor.burst_id !== tx.burstId) {
          this.finishCapture()
        } else if (!tx.stopping) {
          if (!tx.grant || message.floor.burst_index !== tx.grant.burst_index
            || message.floor.granted_at_ms !== tx.grant.granted_at_ms || message.floor.burst_deadline_ms !== tx.grant.burst_deadline_ms) throw new ProtocolError()
          tx.grant = { ...tx.grant, lease_expires_at_ms: message.floor.lease_expires_at_ms }
          this.limitProducer(tx)
        }
        this.flushUplink()
      } else if (tx) {
        if (this.now() - tx.pressedAt > PTT_ATTEMPT_MS) { this.expirePttAttempt(); return }
        const sample = transport.heart.latest ?? tx.clockSample
        this.send(transport, { type: 'ptt_request', request_seq: Number(tx.requestId), clock_sample: { id: sample.id, client_receive_ms: sample.client_receive_ms } })
      } else if (message.floor?.owned) {
        // A released request whose grant was lost is still canceled by its original ID.
        if (!this.canceledRequests.size) throw new ProtocolError()
      }
      return
    }
    if (!transport.joined) {
      this.failCurrent(transport, 'Unexpected server state. Connect again.', 'unexpected_server_state')
      return
    }
    if (message.type === 'channel_state' && message.revision >= transport.revision) {
      transport.revision = message.revision
      this.publish({ participantCount: message.participant_count, remoteTransmitting: message.floor !== null && !message.floor.owned })
      return
    }
    this.handleAudio(transport, message)
  }

  private handleAudio(transport: Transport, message: ServerControl) {
    const tx = this.transmission
    switch (message.type) {
      case 'ptt_granted':
        if (this.debugTrace.enabled) this.recordDebug('ptt', { action: 'grant', request: message.request_seq,
          burst: message.burst_index, timestamp: message.granted_at_ms, offset: message.clock_offset_ms, error: message.clock_error_ms })
        if (this.canceledRequests.has(String(message.request_seq))) {
          this.send(transport, { type: 'ptt_cancel', request_seq: message.request_seq })
          return
        }
        if (!tx || tx.requestId !== String(message.request_seq)) return
        if (this.state.audio !== 'ready') throw new ProtocolError()
        if (!tx.burstId && this.now() - tx.pressedAt > PTT_ATTEMPT_MS) { this.expirePttAttempt(); return }
        if (message.granted_at_ms > message.lease_expires_at_ms || message.lease_expires_at_ms > message.burst_deadline_ms
          || safeTime(message.granted_at_ms + this.policy.max_burst_ms) !== message.burst_deadline_ms) throw new ProtocolError()
        if (tx.burstId) {
          if (!tx.grant || tx.burstId !== message.burst_id || tx.grant.burst_index !== message.burst_index
            || tx.grant.granted_at_ms !== message.granted_at_ms || tx.grant.burst_deadline_ms !== message.burst_deadline_ms
            || tx.grant.clock_offset_ms !== message.clock_offset_ms || tx.grant.clock_error_ms !== message.clock_error_ms) throw new ProtocolError()
          tx.grant = message; this.limitProducer(tx); return
        }
        clearTimeout(tx.timer)
        tx.burstId = message.burst_id
        tx.grant = message
        this.ux('ptt', 'granted_floor', { attempt: tx.diagnosticAttempt })
        tx.buffer = new UplinkBuffer(message.burst_id, this.now(), this.policy, message.clock_offset_ms)
        this.limitProducer(tx)
        this.publish({ quality: 'good', pttError: false, grantMs: Math.round(this.now() - tx.pressedAt) })
        if (this.transmission !== tx || tx.stopping) return
        this.audio!.startCapture(tx.requestId)
        this.limitProducer(tx)
        break
      case 'ptt_denied':
        if (this.debugTrace.enabled) this.recordDebug('ptt', { action: 'refuse', request: message.request_seq })
        if (tx?.requestId === String(message.request_seq)) {
          this.ux('ptt', 'displayed', { attempt: tx.diagnosticAttempt,
            result: message.reason === 'channel_busy' ? 'busy' : 'denied' })
          this.stopTransmission()
          this.audio?.cue('rejected')
          this.publish({ pttError: true, error: message.reason === 'channel_busy' ? 'Channel is busy. Release and try again.' : 'Transmission unavailable. Release and try again.' })
        }
        break
      case 'ptt_ended':
        if (this.debugTrace.enabled) this.recordDebug('terminal', { action: 'receive', request: message.request_seq,
          burst: message.burst_index, final: message.final_next_sequence, resolved: message.resolved_next_sequence,
          kind: message.state, reason: message.result ?? 'wait' })
        if (tx && Number(tx.requestId) === message.request_seq && tx.burstId === null) {
          clearTimeout(tx.timer)
          tx.burstId = message.burst_id
          tx.buffer = new UplinkBuffer(message.burst_id, this.now(), this.policy)
          tx.buffer.end()
          tx.captureStopped = tx.stopping = true
          tx.finalizationDeadline = safeTime(this.now() + this.horizon + this.policy.resume_window_ms)
          this.publish({ ptt: 'ending' })
        }
        if (tx?.burstId === message.burst_id && Number(tx.requestId) === message.request_seq) {
          if (tx.terminal || this.finalizationExpired(tx)) return
          if (message.state === 'sealed') {
            if (message.release_reason !== 'released' && !tx.interrupted) {
              tx.interrupted = true
              this.audio?.cue('interrupted')
            }
            tx.terminal = message
            this.finishCapture()
            this.completeTransmission(tx)
          }
          else {
            if (message.release_reason !== 'released' && !tx.interrupted) {
              tx.interrupted = true
              this.audio?.cue('interrupted')
            }
            this.finishCapture()
          }
        }
        break
      case 'uplink_ack':
        if (this.debugTrace.enabled) this.recordDebug('ack', { action: 'receive', next: message.next_sequence })
        if (tx?.burstId === message.burst_id) {
          if (tx.buffer?.acknowledge(message.next_sequence)) this.now()
          if (tx.grant && message.lease_expires_at_ms !== null) { tx.grant = { ...tx.grant, lease_expires_at_ms: message.lease_expires_at_ms }; this.limitProducer(tx) }
          if (message.lease_expires_at_ms === null) this.finishCapture()
        }
        break
      case 'audio_rejected':
        if (this.debugTrace.enabled) this.recordDebug('ack', { action: 'refuse',
          first: message.first_sequence, next: message.next_sequence, reason: message.reason })
        if (message.reason === 'payload_mismatch') {
          this.failCurrent(transport, 'Conflicting audio payload. Connect again.', 'payload_mismatch')
        } else if (tx?.burstId === message.burst_id && !tx.terminal) {
          if (message.reason === 'server_busy') {
            tx.buffer?.rewind()
            tx.replaying = true
            if (!tx.capacityWarned) {
              tx.capacityWarned = true
              this.audio?.cue('rejected')
              this.publish({ error: 'The server has no space for audio. Retrying within the transmission limits.' })
            }
            return
          }
          tx.buffer?.reject(message.first_sequence, message.next_sequence)
          if (message.reason !== 'invalid_timestamp' && message.reason !== 'expired') this.interruptCapture('Some audio could not be delivered. Release PTT and try again.')
          this.flushUplink()
        }
        break
      case 'burst_released':
        if (tx?.burstId === message.burst_id) {
          if (message.reason !== 'released') this.interruptCapture('Transmission lease ended. Release PTT.')
          else this.finishCapture()
        }
        break
      case 'burst_started':
        this.diagnostics.voiceBusy(true)
        this.receiver?.start(message.burst_id, message.burst_index)
        this.syncReceiveState()
        this.updateDiagnosticVoice()
        break
      case 'burst_gaps':
        this.receiver?.gaps(message.burst_id, message.burst_index, message.ranges)
        break
      case 'burst_sealed':
        this.receiver?.seal(message.burst_id, message.burst_index, message.final_next_sequence, message.resolved_next_sequence, message.result)
        break
      case 'listen_reset':
        if (this.debugTrace.enabled) this.recordDebug('listen', { action: 'reset', burst: message.burst_index, next: message.next_sequence })
        if (!this.receiver) return
        if (message.next_sequence > this.policy.max_burst_ms / FRAME_DURATION_MS) throw new ProtocolError()
        {
          const cursor = { burstIndex: message.burst_index, nextSequence: message.next_sequence }
          this.receiver.reset(cursor)
          this.listen(cursor)
        }
        break
    }
  }

  private receiveMedia(media: MediaEnvelope) {
    this.receiver?.media(media)
  }

  private send(transport: Transport, message: ClientControl): boolean {
    if (this.transport !== transport) return false
    try {
      const traceSend = message.type === 'ping' ? this.traceHeartbeat : this.debugTrace.enabled
      if (traceSend) this.recordDebug('send', {
        action: 'select', kind: message.type, generation: transport.wireGeneration,
        ...(message.type === 'ping' ? { operation: message.id } : {}),
      })
      return this.sendRaw(transport, encodeControl(message), undefined, traceSend)
    } catch {
      this.failCurrent(transport, 'Unable to send to the server. Connect again.', 'send_failed')
      return false
    }
  }

  private sendRaw(transport: Transport, raw: string | Uint8Array, beforeSend?: () => boolean,
    traceSend = this.debugTrace.enabled): boolean {
    if (this.transport !== transport) return false
    try {
      const size = typeof raw === 'string' ? new TextEncoder().encode(raw).length : raw.byteLength
      if (transport.socket.readyState !== WebSocket.OPEN || transport.socket.bufferedAmount + size > MAX_QUEUED_BYTES) {
        if (this.debugTrace.enabled) this.recordDebug('send', { action: 'suppress', bytes: size, generation: transport.wireGeneration })
        this.recover(transport, 'capacity')
        return false
      }
      if (traceSend) this.recordDebug('send', { action: 'select',
        generation: transport.wireGeneration, kind: typeof raw === 'string' ? 'control' : 'media', bytes: size })
      const data = typeof raw === 'string' ? raw : raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength) as ArrayBuffer
      const send = transport.socket.send
      if (beforeSend && !beforeSend()) {
        if (this.debugTrace.enabled) this.recordDebug('send', { action: 'suppress', generation: transport.wireGeneration })
        return false
      }
      // No application callback, logging or serialization may intervene after validation.
      send.call(transport.socket, data)
      if (traceSend) this.recordDebug('send', { action: 'return', generation: transport.wireGeneration })
      return true
    } catch {
      if (this.debugTrace.enabled) this.recordDebug('send', { action: 'throw', generation: transport.wireGeneration })
      this.recover(transport, 'send_failed')
      return false
    }
  }

  private failCurrent(transport: Transport, message: string, code: string) {
    if (this.transport === transport) this.fail(message, code)
  }

  private recover(transport: Transport, reason: RecoveryReason, code?: number, timeout?: PongTimeout) {
    if (this.transport !== transport) return
    if (this.debugTrace.enabled) this.recordDebug('transport', {
      action: 'retry', reason, generation: transport.wireGeneration, ...(code === undefined ? {} : { code }),
      ...(timeout ? { operation: timeout.id, pingSent: timeout.sent, waitMs: timeout.waitMs,
        ...(timeout.latePong ? { kind: 'late_pong' } : {}) } : {}),
    })
    void this.closeSocket(false)
    this.receiver?.interrupted()
    if (!this.capacityBlocked) this.scheduleReconnect(RECOVERY_MESSAGES[reason])
  }

  private scheduleReconnect(message: string) {
    this.outageAt ??= this.now()
    const tx = this.transmission
    if (tx?.buffer && !tx.stopping) this.limitProducer(tx)
    this.publish({ status: 'reconnecting', participantCount: null, remoteTransmitting: false, error: message })
    if (this.reconnectTimer !== undefined) return
    const generation = this.generation
    const delay = RECONNECT_DELAYS_MS[Math.min(this.reconnectAttempt++, RECONNECT_DELAYS_MS.length - 1)]!
    if (delay === 0 && this.state.channel) { this.open(this.state.channel); return }
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = undefined
      if (generation === this.generation && this.state.channel) this.open(this.state.channel)
    }, delay)
  }

  private fail(message: string, code: string) {
    logFailure(code)
    ++this.generation
    void this.closeTransport()
    this.publish({ status: 'error', participantCount: null, remoteTransmitting: false, error: message })
  }

  private closeTransport(): Promise<void> {
    if (this.debugTrace.enabled) this.recordDebug('shutdown', { action: 'request', used: this.receiver?.outstandingFrames ?? 0 })
    this.cancelPing?.()
    for (const event of ['freeze', 'resume', 'visibilitychange']) globalThis.document?.removeEventListener(event, this.lifecycle)
    for (const event of ['pagehide', 'pageshow']) globalThis.removeEventListener?.(event, this.lifecycle)
    clearTimeout(this.reconnectTimer)
    clearInterval(this.monitor)
    this.reconnectTimer = this.monitor = undefined
    this.session = null
    this.capacityBlocked = false
    this.outageAt = null
    this.reconnectAttempt = 0
    this.held = this.releaseRequired = false
    this.resetNotice = null
    if (this.transmission) {
      this.ux('ptt', 'interrupted', { attempt: this.transmission.diagnosticAttempt, reason: 'session_closed' })
      this.audio?.stopCapture(this.transmission.requestId)
      clearTimeout(this.transmission.timer); this.clearFreshTimer(this.transmission); this.transmission = null
    }
    const audio = this.audio
    this.receiver?.closeUnavailable()
    if (!this.receiver?.pending) { this.audio = null; audio?.dispose(); this.receiver = null }
    this.canceledRequests.clear()
    // The next status publish includes resource cleanup without an extra UI notification.
    this.state = Object.freeze({ ...this.state, audio: this.audio ? 'ready' : 'off', audioError: null, ptt: 'idle', receiving: false, pttAvailable: false,
      pttError: false, quality: 'good', rttMs: null, grantMs: null, lostFrames: 0, playbackBlocked: false })
    return this.closeSocket(true)
  }

  private closeSocket(intentional: boolean): Promise<void> {
    const transport = this.transport
    if (!transport) return this.closing
    if (this.transmission) this.clearFreshTimer(this.transmission)
    this.transport = null
    clearTimeout(transport.deadline)
    clearInterval(transport.heartbeat)
    const socket = transport.socket
    socket.onopen = null
    socket.onmessage = null
    socket.onerror = null
    socket.onclose = null
    this.closing = new Promise<void>(resolve => {
      if (socket.readyState === WebSocket.CLOSED) { resolve(); return }
      const finish = () => {
        clearTimeout(deadline)
        socket.removeEventListener('close', finish)
        resolve()
      }
      const deadline = setTimeout(finish, DISCONNECT_TIMEOUT_MS)
      socket.addEventListener('close', finish, { once: true })
      try {
        if (intentional && socket.readyState === WebSocket.OPEN && socket.bufferedAmount < MAX_QUEUED_BYTES - MAX_MESSAGE_BYTES) {
          socket.send(encodeControl({ type: 'disconnect' }))
        }
      } catch { logFailure('disconnect_send_failed') }
      try { socket.close(intentional ? 1000 : 4000) } catch { logFailure('socket_close_failed'); finish() }
    })
    return this.closing
  }
}
