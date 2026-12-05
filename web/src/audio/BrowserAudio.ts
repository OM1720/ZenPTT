// Owns microphone permission, AudioContext/worklet resources, device changes, and local cues.
// Bridges ClientAudio commands and render acknowledgements with playback-generation fencing.
import workletUrl from './processor.ts?worker&url'
import wasmUrl from '../generated/opus.wasm?url'
import type { AudioCommand, AudioEvents, AudioReply, ClientAudio } from './messages'
import type { PlaybackCursor } from '../recovery'
import { OpusCodec } from './OpusCodec'
import { MAX_BURST_FRAMES, PLAYBACK_SAMPLE_RATE } from '../mediaLimits'

const WORKLET_READY_TIMEOUT_MS = 5000
const PTT_CUE_TONE_MS = 100
const REJECTION_CUE_GAP_MS = PTT_CUE_TONE_MS
const FREE_CUE_MS = 40
const INTERRUPTED_CUE_MS = 220
const CUE_RAMP_SECONDS = 0.004
const CUE_FREQUENCY_HZ = { free: 680, rejected: 360, grant: 1200, interrupted: 700 }
type Cue = keyof typeof CUE_FREQUENCY_HZ

export function audioErrorMessage(error: unknown): string {
  const name = error instanceof DOMException ? error.name : ''
  if (name === 'NotAllowedError' || name === 'SecurityError') return 'Microphone permission denied. Allow access in your browser and try again.'
  if (name === 'NotFoundError') return 'No microphone found. Connect a microphone and try again.'
  if (name === 'OverconstrainedError') return 'Selected microphone is unavailable. Choose System default in Settings.'
  if (name === 'NotReadableError') return 'Microphone is unavailable or in use. Check the device and try again.'
  return 'Audio could not start. Check your microphone and try again.'
}

export class BrowserAudio implements ClientAudio {
  private context: AudioContext | null = null
  private stream: MediaStream | null = null
  private source: MediaStreamAudioSourceNode | null = null
  private node: AudioWorkletNode | null = null
  private encoder: OpusCodec | null = null
  private encoderRequest: string | null = null
  private disposed = false
  private failed = false
  private pendingFrames = 0
  private readonly pending = new Map<string, { cursor: PlaybackCursor; frame: boolean }>()
  private limit = MAX_BURST_FRAMES
  private grantCue: AudioBufferSourceNode | null = null
  private captureRequest: string | null = null
  private captureLimitAt = Infinity
  private microphoneChange = 0
  private indicator: AudioBufferSourceNode | null = null
  private feedbackAfterRejection: 'free' | 'interrupted' | null = null
  private rejecting = false
  private debugSegment: string | null = null
  private debugClosing: { segment: string; resolve: () => void; reject: () => void } | null = null
  private debugOpened = false

  constructor(private readonly events: AudioEvents) {}

  async setDebugTrace(segment: string | null) {
    if (segment === this.debugSegment) return
    const previous = this.debugSegment
    this.debugSegment = segment
    if (this.disposed || this.failed) {
      if (this.debugOpened) throw new Error('Trace source unavailable')
      return
    }
    if (!this.node) return
    const closed = previous ? new Promise<void>((resolve, reject) => {
      this.debugClosing = { segment: previous, resolve, reject: () => reject(new Error('Trace source closed')) }
    }) : Promise.resolve()
    this.post({ type: 'debug', segment })
    this.debugOpened ||= segment !== null
    await closed
  }

  async resumePlayback(deviceId = ''): Promise<void> {
    if (this.failed || this.disposed || !this.context) throw new Error('Audio unavailable')
    await this.context.resume()
    if (this.stream?.getAudioTracks().some(track => track.readyState !== 'live')) await this.changeMicrophone(deviceId)
  }

  private constraints(deviceId: string): MediaStreamConstraints {
    return { audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true,
      ...(deviceId ? { deviceId: { exact: deviceId } } : {}) } }
  }

  async prepare(deviceId = ''): Promise<void> {
    // Both calls happen directly in the user's gesture, before the first await.
    const context = new AudioContext({ sampleRate: PLAYBACK_SAMPLE_RATE, latencyHint: 'interactive' })
    this.context = context
    const resume = context.resume()
    const microphone = navigator.mediaDevices.getUserMedia(this.constraints(deviceId)).then(stream => {
      stream.getAudioTracks().forEach(track => { track.enabled = false })
      if (this.disposed) stream.getTracks().forEach(track => track.stop())
      else this.stream = stream
      return stream
    })
    try {
      const [stream, module] = await Promise.all([
        microphone,
        fetch(wasmUrl).then(response => {
          if (!response.ok) throw new Error('Codec unavailable')
          return response.arrayBuffer()
        }).then(bytes => WebAssembly.compile(bytes)),
        resume,
        context.audioWorklet.addModule(workletUrl),
      ])
      if (this.disposed) return
      if (context.state !== 'running' || context.sampleRate !== PLAYBACK_SAMPLE_RATE) throw new Error('Audio context unavailable')
      this.encoder = new OpusCodec(module)
      const node = new AudioWorkletNode(context, 'zenptt-audio', {
        numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
        channelCount: 1, channelCountMode: 'explicit', processorOptions: { module },
      })
      this.node = node
      await new Promise<void>((resolve, reject) => {
        const deadline = setTimeout(() => reject(new Error('Audio worklet timed out')), WORKLET_READY_TIMEOUT_MS)
        node.onprocessorerror = () => {
          clearTimeout(deadline)
          reject(new Error('Audio processor failed'))
          if (!this.disposed) { this.failed = true; this.loseAll('processor_failure'); this.events.error('Audio processing stopped. Reconnect to the channel.') }
        }
        node.port.onmessage = (event: MessageEvent<AudioReply>) => {
          if (this.disposed) return
          const message = event.data
          try {
            if (message.debug && (message.debug.segment === this.debugSegment || message.debug.segment === this.debugClosing?.segment)) this.events.debug?.({
            action: message.type === 'debug' ? message.closed ? 'close' : 'open' : 'receive',
            kind: message.type === 'debug' ? 'control' : message.type,
            ordinal: message.debug.ordinal, renderFrame: message.renderFrame ?? 0,
            queued: message.queuedFrames ?? 0,
            ...(message.debug.capturePending !== undefined ? { used: message.debug.capturePending } : {}),
            ...(message.debug.decoded !== undefined ? { decoded: message.debug.decoded, decoder: message.debug.decoder ?? 0 } : {}),
            ...('cursor' in message ? { burst: message.cursor.burstIndex, next: message.cursor.nextSequence } : {}),
            ...(message.captureSequence !== undefined ? { next: message.captureSequence } : {}),
            ...(message.type === 'capture_failed' && message.reason ? { reason: message.reason } : {}),
          }, 'cursor' in message ? message.cursor : undefined)
          } catch {
            try { this.events.debugFailed?.() } catch { /* Trace observers cannot interrupt audio delivery. */ }
          }
          if (message.type === 'debug' && message.closed && message.segment === this.debugClosing?.segment) {
            if (message.debug?.segment === message.segment && message.debug.ordinal === message.ordinal) this.debugClosing.resolve()
            else this.debugClosing.reject()
            this.debugClosing = null
          }
          if (message.type === 'ready') { clearTimeout(deadline); resolve() }
          else if (message.type === 'capture_started') {
            if (this.captureRequest === message.requestId) this.events.captureStarted?.(message.requestId)
          }
          else if (message.type === 'captured') this.encodeCaptured(message)
          else if (message.type === 'stopped') {
            if (this.encoderRequest === message.requestId) this.encoderRequest = null
            this.events.captureEnded(message.requestId)
          }
          else if (message.type === 'capture_failed') this.events.captureFailed?.(message.requestId, message.reason ?? 'capture')
          else if (message.type === 'capture_expired') this.events.captureExpired(message.requestId)
          else if (message.type === 'quality') this.events.quality(message.lostFrames, message.blocked)
          else if (message.type === 'transferred') {
            if (this.pending.has(this.key(message.cursor))) this.events.transferred?.(message.cursor)
          }
          else if (message.type === 'played' || message.type === 'lost') {
            const key = this.key(message.cursor), held = this.pending.get(key)
            if (held) {
              this.pending.delete(key)
              if (held.frame) this.pendingFrames--
              if (message.type === 'lost') this.events.lost?.(held.cursor, message.cause)
              else this.events.played(held.cursor)
            }
          }
          else if (message.type === 'playback') this.events.playback(message.active)
          else if (message.type === 'error') {
            clearTimeout(deadline)
            reject(new Error('Audio processor failed'))
            this.failed = true; this.loseAll('processor_failure')
            this.events.error('Audio processing stopped. Reconnect to the channel.')
          }
        }
      })
      if (this.disposed) return
      this.source = context.createMediaStreamSource(stream)
      this.source.connect(node)
      node.connect(context.destination)
      for (const track of stream.getAudioTracks()) {
        track.onended = () => { if (!this.disposed) this.events.error('Microphone disconnected. Connect it and reconnect to the channel.') }
      }
      context.onstatechange = () => {
        if (!this.disposed && context.state !== 'running') this.events.discontinuity?.()
      }
      this.setQueueLimit(this.limit)
      if (this.debugSegment) this.post({ type: 'debug', segment: this.debugSegment })
    } catch (error) {
      this.dispose()
      throw error
    }
  }

  private encodeCaptured(message: Extract<AudioReply, { type: 'captured' }>) {
    let packet: Uint8Array | undefined, readyAt = 0
    let failure: 'encoding' | 'transfer' | undefined, expired = false
    if (message.requestId === this.encoderRequest && this.encoder) {
      if (performance.now() >= this.captureLimitAt) { this.encoderRequest = null; expired = true }
      else {
        try { packet = this.encoder.encode(message.samples); readyAt = Math.floor(performance.now()) }
        catch { this.encoderRequest = null; failure = 'encoding' }
      }
    }
    // Return raw-PCM credit before a packet callback can synchronously request its stop tail.
    if (!this.disposed && !this.failed && this.node) {
      try { this.post({ type: 'capture_ack', requestId: message.requestId, sequence: message.captureSequence }) }
      catch {
        if (this.encoderRequest === message.requestId) this.encoderRequest = null
        failure ??= 'transfer'
      }
    }
    if (packet) this.events.packet(message.requestId, packet, readyAt)
    if (failure) this.events.captureFailed?.(message.requestId, failure)
    else if (expired) this.events.captureExpired(message.requestId)
  }

  private post(command: AudioCommand) {
    if (this.disposed || this.failed || !this.node) throw new Error('Audio unavailable')
    this.node.port.postMessage(command)
  }
  private key(cursor: PlaybackCursor) { return `${cursor.incarnation}:${cursor.burstId}:${cursor.burstIndex}:${cursor.nextSequence}` }
  private loseAll(cause: string) {
    const held = [...this.pending.values()]
    this.pending.clear(); this.pendingFrames = 0
    for (const entry of held) this.events.lost?.(entry.cursor, cause)
  }
  async changeMicrophone(deviceId: string): Promise<void> {
    if (!this.context || !this.node || this.disposed) return
    const generation = ++this.microphoneChange
    const stream = await navigator.mediaDevices.getUserMedia(this.constraints(deviceId))
    stream.getAudioTracks().forEach(track => { track.enabled = false })
    if (this.disposed || generation !== this.microphoneChange) { stream.getTracks().forEach(track => track.stop()); return }
    let source: MediaStreamAudioSourceNode
    try { source = this.context.createMediaStreamSource(stream); source.connect(this.node) }
    catch (error) { stream.getTracks().forEach(track => track.stop()); throw error }
    this.stream?.getTracks().forEach(track => { track.onended = null; track.stop() })
    this.source?.disconnect()
    this.stream = stream
    this.source = source
    stream.getAudioTracks().forEach(track => {
      track.onended = () => { if (!this.disposed) this.events.error('Microphone disconnected. Connect it and reconnect to the channel.') }
    })
  }

  private stopCue() {
    const source = this.indicator
    this.indicator = this.grantCue = null
    this.rejecting = false
    this.feedbackAfterRejection = null
    source?.stop()
  }

  cue(kind: Exclude<Cue, 'grant'>) {
    if (this.rejecting && kind !== 'rejected') {
      this.feedbackAfterRejection = kind
      return
    }
    if (kind !== 'rejected') { this.playCue(kind); return }
    this.rejecting = !!this.playCue(kind, () => {
      const next = this.feedbackAfterRejection
      this.rejecting = false
      this.feedbackAfterRejection = null
      if (next) this.playCue(next)
    })
  }

  private playCue(kind: Cue, completed?: () => void): AudioBufferSourceNode | null {
    const context = this.context
    if (this.disposed || !context || context.state !== 'running') return null
    try {
      this.stopCue()
      const tone = PTT_CUE_TONE_MS / 1000
      const secondTone = tone + REJECTION_CUE_GAP_MS / 1000
      const duration = kind === 'free' ? FREE_CUE_MS / 1000 : kind === 'rejected' ? secondTone + tone
        : kind === 'grant' ? tone : INTERRUPTED_CUE_MS / 1000
      const buffer = context.createBuffer(1, Math.round(context.sampleRate * duration), context.sampleRate)
      const pcm = buffer.getChannelData(0)
      for (let i = 0; i < pcm.length; i++) {
        const t = i / context.sampleRate
        const toneTime = kind === 'rejected' && t >= secondTone ? t - secondTone : t
        const toneDuration = kind === 'rejected' ? tone : duration
        const frequency = CUE_FREQUENCY_HZ[kind] - (kind === 'interrupted' ? 175 * t / duration : 0)
        const envelope = Math.max(0, Math.min(1, toneTime / CUE_RAMP_SECONDS, (toneDuration - toneTime) / CUE_RAMP_SECONDS))
        pcm[i] = Math.sin(2 * Math.PI * frequency * toneTime) * (kind === 'free' ? 0.22 * Math.exp(-t * 90) : 0.25) * envelope
      }
      const source = context.createBufferSource()
      source.buffer = buffer
      source.connect(context.destination)
      source.onended = () => {
        source.disconnect()
        if (this.indicator !== source) return
        this.indicator = this.grantCue = null
        completed?.()
      }
      source.start()
      this.indicator = source
      return source
    } catch { return null }
  }

  startCapture(requestId: string) {
    this.captureRequest = requestId
    this.captureLimitAt = Infinity
    this.grantCue = this.playCue('grant', () => {
      if (this.disposed || this.captureRequest !== requestId) return
      if (this.context?.state !== 'running' || this.failed) {
        this.events.captureFailed?.(requestId, 'capture')
        return
      }
      if (performance.now() >= this.captureLimitAt) {
        this.events.captureExpired(requestId)
        return
      }
      try {
        this.encoder!.resetEncoder()
        this.encoderRequest = requestId
        this.stream?.getAudioTracks().forEach(track => { track.enabled = true })
        this.post({ type: 'capture', requestId })
        if (Number.isFinite(this.captureLimitAt)) this.post({ type: 'capture_limit', requestId, milliseconds: Math.max(0, this.captureLimitAt - performance.now()) })
      } catch {
        this.encoderRequest = null
        this.stream?.getAudioTracks().forEach(track => { track.enabled = false })
        this.events.captureFailed?.(requestId, 'capture')
      }
    })
    if (!this.grantCue) this.events.captureFailed?.(requestId, 'capture')
  }
  stopCapture(requestId: string) {
    if (this.captureRequest === requestId) {
      this.captureRequest = null
      if (this.grantCue) this.stopCue()
      this.stream?.getAudioTracks().forEach(track => { track.enabled = false })
    }
    if (!this.failed) this.post({ type: 'stop', requestId })
  }
  limitCapture(requestId: string, milliseconds: number | null) {
    if (this.captureRequest === requestId) this.captureLimitAt = milliseconds === null ? Infinity : performance.now() + milliseconds
    this.post({ type: 'capture_limit', requestId, milliseconds })
  }
  startBurst(burstId: string) { this.post({ type: 'start', burstId }) }
  play(packet: Uint8Array | null, cursor: PlaybackCursor) {
    if (this.pendingFrames >= this.limit) throw new Error('Incoming audio queue is full')
    const key = this.key(cursor)
    if (this.pending.has(key)) throw new Error('Duplicate transfer')
    this.pending.set(key, { cursor: { ...cursor }, frame: true })
    this.pendingFrames++
    try { this.post({ type: 'frame', packet, cursor }) }
    catch (error) { this.pending.delete(key); this.pendingFrames--; throw error }
  }
  endBurst(cursor: PlaybackCursor) {
    this.pending.set(this.key(cursor), { cursor: { ...cursor }, frame: false })
    try { this.post({ type: 'end', cursor }) }
    catch { this.pending.delete(this.key(cursor)); this.events.lost?.(cursor, 'transfer_failure') }
  }
  setQueueLimit(frames: number) { this.limit = frames; this.post({ type: 'limit', frames }) }
  dispose() {
    if (this.disposed) return
    this.disposed = true
    this.debugClosing?.reject(); this.debugClosing = null
    this.loseAll('explicit_discard')
    this.stopCue()
    this.stream?.getTracks().forEach(track => { track.onended = null; track.stop() })
    this.source?.disconnect()
    this.node?.disconnect()
    this.node?.port.close()
    if (this.context) {
      this.context.onstatechange = null
      void this.context.close().catch(() => {})
    }
    this.stream = this.source = this.node = this.context = null
    this.encoder = null; this.encoderRequest = null
  }
}
