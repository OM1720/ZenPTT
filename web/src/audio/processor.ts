// Captures/resamples bounded PCM and decodes ordered playback on the audio render thread.
// Enforces render-clock capture limits and reports consumed cursors back to the session owner.
import { OpusCodec } from './OpusCodec'
import { Resampler } from './Resampler'
import type { AudioCommand, AudioReply } from './messages'
import type { PlaybackCursor } from '../recovery'
import { CAPTURE_FRAME_SAMPLES, CAPTURE_SAMPLE_RATE, FRAME_DURATION_MS,
  MAX_BURST_FRAMES, PLAYBACK_FRAME_SAMPLES, PLAYBACK_SAMPLE_RATE } from '../mediaLimits'

declare const sampleRate: number
declare const currentFrame: number
declare class AudioWorkletProcessor {
  readonly port: MessagePort
}
declare function registerProcessor(name: string, processor: new (options: { processorOptions: { module: WebAssembly.Module } }) => AudioWorkletProcessor): void

interface QueuedFrame { packet: Uint8Array | null; end: boolean; pcm?: Float32Array; burstId: string; cursor: PlaybackCursor; lostFrames: number }

const PLAYBACK_START_DELAY_MS = 260
// Include the frame consumed at startup in addition to the startup reserve.
const PLAYBACK_START_FRAMES = Math.ceil(PLAYBACK_START_DELAY_MS / FRAME_DURATION_MS) + 1
const CAPTURE_PENDING_FRAMES = 3
const CONCEALED_GAP_FRAMES = 3
const GAP_STATIC_GAIN = 0.12
// One frame of static occupies the fourth lost frame, with no added playback time.
const gapStatic = Float32Array.from({ length: PLAYBACK_FRAME_SAMPLES }, () => (Math.random() * 2 - 1) * GAP_STATIC_GAIN)
const gapSilence = new Float32Array(PLAYBACK_FRAME_SAMPLES)

class ZenAudioProcessor extends AudioWorkletProcessor {
  private readonly codec: OpusCodec
  private resampler = new Resampler(sampleRate, CAPTURE_SAMPLE_RATE)
  private captureId: string | null = null
  private captureCount = 0
  private lastCaptureId: string | null = null
  private readonly capturePending = new Set<string>()
  private readonly captureFrame = new Float32Array(CAPTURE_FRAME_SAMPLES)
  private captureOffset = 0
  private captureDeadline = Infinity
  private captureAbsoluteDeadline = Infinity
  private burstId = ''
  private losses = 0
  private lostFrames = 0
  private lastQuality = ''
  private queue: QueuedFrame[] = []
  private offset = 0
  private limit = MAX_BURST_FRAMES
  private queuedFrames = 0
  private playingBurst = ''
  private startAt = 0
  private active = false
  private failed = false
  private debugSegment: string | null = null
  private debugOrdinal = 0
  private debugDecoded = 0
  private debugDecoder = 0

  constructor(options: { processorOptions: { module: WebAssembly.Module } }) {
    super()
    this.codec = new OpusCodec(options.processorOptions.module)
    if (sampleRate !== PLAYBACK_SAMPLE_RATE) throw new Error('Unexpected audio context sample rate')
    this.port.onmessage = (event: MessageEvent<AudioCommand>) => {
      if (this.failed) return
      try { this.command(event.data) } catch {
        const m = event.data
        if (m.type === 'capture' || m.type === 'stop' || m.type === 'capture_limit') { this.captureFailed(m.requestId); return }
        if (m.type === 'frame' || m.type === 'end') this.reply({ type: 'lost', cursor: m.cursor, frame: m.type === 'frame', cause: 'decode_or_queue_failure' })
        this.fail()
      }
    }
    this.reply({ type: 'ready' })
  }

  private reply(message: AudioReply, transfer?: Transferable[]) {
    const reply = this.debugSegment
      ? { renderFrame: currentFrame, queuedFrames: this.queuedFrames, ...message,
        debug: { segment: this.debugSegment, ordinal: ++this.debugOrdinal, decoded: this.debugDecoded, decoder: this.debugDecoder, capturePending: this.capturePending.size } }
      : { renderFrame: currentFrame, queuedFrames: this.queuedFrames, ...message }
    if (transfer) this.port.postMessage(reply, transfer)
    else this.port.postMessage(reply)
  }
  private fail() {
    this.failed = true
    this.captureId = null
    for (const frame of this.queue) this.reply({ type: 'lost', cursor: frame.cursor, frame: !frame.end, cause: 'rendering_failure' })
    this.queue = []
    this.reply({ type: 'error' })
  }
  private command(message: AudioCommand) {
    switch (message.type) {
      case 'debug': {
        const previous = this.debugSegment
        if (message.segment === previous) return
        if (previous) this.reply({ type: 'debug', segment: previous, ordinal: this.debugOrdinal + 1, closed: true })
        this.debugSegment = message.segment
        this.debugOrdinal = 0
        this.debugDecoded = this.debugDecoder = 0
        if (this.debugSegment) this.reply({ type: 'debug', segment: this.debugSegment, ordinal: 1, closed: false })
        break
      }
      case 'capture':
        this.resampler = new Resampler(sampleRate, CAPTURE_SAMPLE_RATE)
        this.captureId = this.lastCaptureId = message.requestId
        this.captureOffset = this.captureCount = 0
        this.captureAbsoluteDeadline = this.captureDeadline =
          currentFrame + sampleRate * (MAX_BURST_FRAMES * FRAME_DURATION_MS) / 1000
        this.reply({ type: 'capture_started', requestId: message.requestId })
        break
      case 'capture_ack':
        this.capturePending.delete(`${message.requestId}:${message.sequence}`)
        break
      case 'capture_limit':
        if (this.captureId === message.requestId) this.captureDeadline = message.milliseconds === null ? this.captureAbsoluteDeadline : Math.min(this.captureAbsoluteDeadline, currentFrame + sampleRate * message.milliseconds / 1000)
        break
      case 'stop': {
        const paddedSamples = this.captureId === message.requestId && this.captureOffset ? CAPTURE_FRAME_SAMPLES - this.captureOffset : 0
        if (this.captureId === message.requestId) {
          if (this.captureOffset && this.captureCount < MAX_BURST_FRAMES) {
            this.captureFrame.fill(0, this.captureOffset)
            this.emitPacket()
          }
          this.captureId = null
        }
        this.reply({ type: 'stopped', requestId: message.requestId, captureFrames: message.requestId === this.lastCaptureId ? this.captureCount : 0, paddedSamples })
        break
      }
      case 'start':
        this.burstId = message.burstId
        break
      case 'frame': {
        if (this.queuedFrames >= this.limit) {
          this.reply({ type: 'lost', cursor: message.cursor, frame: true, cause: 'transfer_capacity' })
          return
        }
        this.queue.push({ packet: message.packet, end: false, burstId: this.burstId, cursor: message.cursor, lostFrames: 0 })
        this.queuedFrames++
        this.reply({ type: 'transferred', cursor: message.cursor, frame: true })
        if (!this.active) {
          this.active = true
          this.reply({ type: 'playback', active: true })
        }
        break
      }
      case 'end':
        if (this.queue.length >= this.limit * 2 + 2) throw new Error('Receive queue full')
        this.queue.push({ packet: null, end: true, burstId: this.burstId, cursor: message.cursor, lostFrames: 0 })
        this.reply({ type: 'transferred', cursor: message.cursor, frame: false })
        break
      case 'limit': this.limit = message.frames; break
    }
  }

  private captureFailed(requestId: string, reason: 'capture' | 'capacity' = 'capture') {
    this.captureId = null
    this.captureOffset = 0
    this.reply({ type: 'capture_failed', requestId, reason })
  }

  private emitPacket() {
    if (this.captureId && this.captureCount < MAX_BURST_FRAMES) {
      if (this.capturePending.size >= CAPTURE_PENDING_FRAMES) {
        this.captureFailed(this.captureId, 'capacity')
      } else {
        const key = `${this.captureId}:${this.captureCount}`
        this.capturePending.add(key)
        try {
          // Ready Opus never waits in MessagePort; encoding and enqueue share the elapsed-clock owner.
          const samples = this.captureFrame.slice()
          this.reply({ type: 'captured', requestId: this.captureId, samples, captureSequence: this.captureCount }, [samples.buffer])
          this.captureCount++
        } catch { this.capturePending.delete(key); this.captureFailed(this.captureId) }
      }
    }
    this.captureOffset = 0
  }

  private quality(lostFrames: number, blocked: boolean, renderFrame: number) {
    const key = `${lostFrames}:${blocked}`
    if (key === this.lastQuality) return
    this.lastQuality = key
    this.reply({ type: 'quality', lostFrames, blocked, renderFrame })
  }

  process(inputs: Float32Array[][], outputs: Float32Array[][]): boolean {
    if (this.failed) return false
    try {
      const input = inputs[0]?.[0]
      if (this.captureId && currentFrame >= this.captureDeadline) {
        const requestId = this.captureId
        const paddedSamples = this.captureOffset ? CAPTURE_FRAME_SAMPLES - this.captureOffset : 0
        if (this.captureOffset && this.captureCount < MAX_BURST_FRAMES) { this.captureFrame.fill(0, this.captureOffset); this.emitPacket() }
        this.captureId = null
        this.reply({ type: 'capture_expired', requestId, captureFrames: this.captureCount, paddedSamples })
      }
      if (this.captureId && input && this.captureCount < MAX_BURST_FRAMES) {
        for (const sample of this.resampler.push(input)) {
          this.captureFrame[this.captureOffset++] = sample
          if (this.captureOffset === CAPTURE_FRAME_SAMPLES) this.emitPacket()
        }
      }
      const output = outputs[0]?.[0]
      if (!output) return true
      for (let i = 0; i < output.length; i++) {
        while (this.queue.length && this.queue[0]!.end) {
          const end = this.queue.shift()!
          this.reply({ type: 'played', cursor: end.cursor, frame: false, renderFrame: currentFrame + i })
          this.playingBurst = ''
        }
        const frame = this.queue[0]
        if (!frame) {
          if (this.playingBurst) this.quality(this.lostFrames, true, currentFrame + i)
          if (this.active) { this.active = false; this.reply({ type: 'playback', active: false }) }
          break
        }
        if (this.playingBurst !== frame.burstId) {
          this.codec.resetDecoder()
          if (this.debugSegment) this.debugDecoder++
          this.losses = this.lostFrames = 0
          this.playingBurst = frame.burstId
          this.startAt = currentFrame + i + sampleRate * PLAYBACK_START_DELAY_MS / 1000
        }
        if (currentFrame + i < this.startAt) {
          if (this.queuedFrames < PLAYBACK_START_FRAMES) continue
          this.startAt = currentFrame + i
        }
        if (!frame.pcm) {
          try {
            if (frame.packet) { this.losses = 0; frame.pcm = this.codec.decode(frame.packet) }
            else {
              this.losses++; this.lostFrames++
              if (this.losses <= CONCEALED_GAP_FRAMES) frame.pcm = this.codec.decode(null)
              else if (this.losses === CONCEALED_GAP_FRAMES + 1) {
                frame.pcm = gapStatic
                this.codec.resetDecoder()
              } else frame.pcm = gapSilence
            }
            frame.lostFrames = this.lostFrames
            if (this.debugSegment) this.debugDecoded++
          } catch {
            this.queue.shift(); this.queuedFrames--
            this.reply({ type: 'lost', cursor: frame.cursor, frame: true, cause: 'decode_failure' })
            continue
          }
        }
        if (this.offset === 0) this.quality(frame.lostFrames, false, currentFrame + i)
        output[i] = frame.pcm![this.offset++]!
        if (this.offset === frame.pcm!.length) {
          this.offset = 0
          this.queue.shift()
          this.queuedFrames--
          this.reply({ type: 'played', cursor: frame.cursor, frame: true, renderFrame: currentFrame + i + 1 })
        }
      }
    } catch { this.fail(); return false }
    return true
  }
}

registerProcessor('zenptt-audio', ZenAudioProcessor)
