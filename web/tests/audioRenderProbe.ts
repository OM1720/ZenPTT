// Test-only wrapper: observe the actual processor quantum without replacing its output.
// Serialized into the AudioWorklet realm before the application registers its processor.
import type { Page, TestInfo } from '@playwright/test'
import { existsSync, readFileSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'

export interface AudioEvidence {
  available: boolean
  collectionError: string | null
  [key: string]: unknown
}

export async function attachAudioEvidence(page: Page, testInfo: TestInfo, name: string,
  captured?: AudioEvidence): Promise<string | null> {
  let evidence: AudioEvidence, error: string | null
  try { evidence = captured ?? await page.evaluate(() => window.audioProbe.evidence()); error = evidence.collectionError }
  catch (cause) { error = String(cause); evidence = { available: false, collectionError: error } }
  if (process.env.ZENPTT_V5_WEB_IDENTITY) {
    try { evidence = { ...evidence, jobIdentity: JSON.parse(process.env.ZENPTT_V5_WEB_IDENTITY) } }
    catch (cause) { error = `Invalid owning web job identity: ${String(cause)}`; evidence = { ...evidence, collectionError: error } }
  }
  try { await testInfo.attach(name, { body: JSON.stringify(evidence), contentType: 'application/json' }) }
  catch (cause) { error = [error, `Attachment failed: ${String(cause)}`].filter(Boolean).join('; ') }
  if (error) testInfo.annotations.push({ type: 'audio-evidence-error', description: `${name}: ${error}` })
  return error
}

interface Processor {
  port: MessagePort
  process(inputs: Float32Array[][], outputs: Float32Array[][], parameters: Record<string, Float32Array>): boolean
}
type ProcessorConstructor = new (options: unknown) => Processor
declare let registerProcessor: (name: string, processor: ProcessorConstructor) => void
declare const sampleRate: number
declare const currentFrame: number

export function installAudioRenderProbe() {
  const register = registerProcessor
  registerProcessor = (name, Base) => {
    if (name !== 'zenptt-audio') { register(name, Base); return }
    const recordings = new WeakMap<Processor, {
      input: Float32Array; output: Float32Array; offset: number; truncated: boolean
      blocks: { renderFrame: number; offset: number; samples: number; inputSamples: number; outputSamples: number; witness?: number | null }[]
    }>()
    register(name, class extends Base {
      constructor(options: unknown) {
        super(options)
        // Keep recorder state outside the instance: application fields must never collide.
        // The selected browser case has a 30-second limit; PCM storage stays bounded.
        const recording = { input: new Float32Array(sampleRate * 30), output: new Float32Array(sampleRate * 30),
          offset: 0, truncated: false, blocks: [] }
        recordings.set(this, recording)
        const port = this.port
        const post = port.postMessage
        port.postMessage = (message, ...options: unknown[]) => {
          // Capture commands arrive between quanta. The physical PCM offset stays
          // exact even when Chrome repeats the currentFrame label at the boundary.
          const observed = message?.type === 'capture_started' || message?.type === 'stopped'
            ? { ...message, renderOffset: recording.offset } : message
          Reflect.apply(post, port, [observed, ...options])
        }
        this.port.addEventListener('message', event => {
          if (event.data?.type !== 'test_audio_snapshot') return
          const input = recording.input.slice(0, recording.offset), output = recording.output.slice(0, recording.offset)
          this.port.postMessage({ type: 'test_audio_snapshot', id: event.data.id,
            sampleRate, renderFrame: currentFrame, truncated: recording.truncated,
            blocks: recording.blocks, input, output }, [input.buffer, output.buffer])
        })
      }

      process(inputs: Float32Array[][], outputs: Float32Array[][], parameters: Record<string, Float32Array>) {
        const recording = recordings.get(this)!
        const input = inputs[0]?.[0], output = outputs[0]?.[0]
        const samples = output?.length ?? input?.length ?? 0
        const record = samples > 0 && recording.offset + samples <= recording.input.length
        if (record && input) recording.input.set(input.subarray(0, samples), recording.offset)
        // A separate numbered AudioBuffer is visible only to the local recorder.
        // It proves sample continuity independently of the browser's frame labels.
        const witness = inputs[1]?.[0]
        const first = witness?.[0]
        const continuous = witness && first !== undefined && witness.length === samples &&
          Number.isSafeInteger(first) && first > 0 && witness.every((v, i) => v === first + i)
        const running = super.process(inputs.length === 2 ? [inputs[0]!] : inputs, outputs, parameters)
        if (record) {
          if (output) recording.output.set(output, recording.offset)
          recording.blocks.push({ renderFrame: currentFrame, offset: recording.offset, samples,
            inputSamples: input?.length ?? 0, outputSamples: output?.length ?? 0,
            ...(inputs.length === 2 ? { witness: continuous ? first : null } : {}) })
          recording.offset += samples
        } else if (samples) recording.truncated = true
        return running
      }
    })
  }
}

export const audioRenderProbeSource = `(${installAudioRenderProbe.toString()})()`

// Served by the test-only Compose mount; never copied into the delivery build.
export const audioRenderProbeUrl = '/web/test-audio/audio-render-probe.js'

export function renderPcm(evidence: AudioEvidence) {
  if (evidence.collectionError || evidence.sampleRate !== 48000) throw new Error('Incomplete audio render evidence')
  const render = evidence.render as { available?: boolean; truncated?: boolean; blocks?: {
    renderFrame: number; offset: number; samples: number; inputSamples: number; outputSamples: number
  }[]; input?: string; output?: string } | undefined
  if (!render?.available || render.truncated || !render.blocks?.length ||
      typeof render.input !== 'string' || typeof render.output !== 'string') {
    throw new Error('Incomplete audio render evidence')
  }
  const decode = (value: string) => {
    const bytes = Buffer.from(value, 'base64')
    if (bytes.length % 4) throw new Error('Invalid audio render PCM')
    return Float32Array.from({ length: bytes.length / 4 }, (_, i) => bytes.readFloatLE(i * 4))
  }
  const input = decode(render.input), output = decode(render.output)
  let offset = 0
  for (const block of render.blocks) {
    if (!Number.isSafeInteger(block.renderFrame) || block.renderFrame < 0 ||
        block.offset !== offset || block.samples !== 128 ||
        ![0, 128].includes(block.inputSamples) || ![0, 128].includes(block.outputSamples)) {
      throw new Error('Audio render quantum is missing or incomplete')
    }
    offset += block.samples
  }
  if (input.length !== offset || output.length !== offset ||
      !input.every(Number.isFinite) || !output.every(Number.isFinite)) {
    throw new Error('Audio render PCM length or value is invalid')
  }
  return { input, output, blocks: render.blocks }
}

export function renderInterval(pcm: ReturnType<typeof renderPcm>, start: number, end: number,
  channel: 'input' | 'output') {
  const first = Math.floor(start / 128) * 128, last = Math.ceil(end / 128) * 128
  const blocks = pcm.blocks.filter(block => block.renderFrame >= first && block.renderFrame < last)
  let frame = first, previousFrame = first - 128
  for (const block of blocks) {
    // Retain raw repeated clocks only with exact catch-up; never repair recorded PCM.
    const staleClock = block.renderFrame === previousFrame && block.renderFrame < frame
    if ((block.renderFrame !== frame && !staleClock) || block[`${channel}Samples`] !== 128) {
      throw new Error('Audio render quantum is missing or incomplete within the transmission')
    }
    previousFrame = block.renderFrame
    frame += block.samples
  }
  if (!blocks.length || frame !== last || previousFrame + 128 !== last) {
    throw new Error('Audio transmission falls outside complete render quanta')
  }
  const firstOffset = blocks[0]!.offset + start - first
  return pcm[channel].slice(firstOffset, firstOffset + end - start)
}

export function capturedRenderInput(pcm: ReturnType<typeof renderPcm>, start: number, end: number) {
  if (!Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 0 ||
      start >= end || end > pcm.input.length || start % 128 || end % 128 ||
      pcm.blocks.slice(start / 128, end / 128).some(block => block.inputSamples !== 128)) {
    throw new Error('Audio capture falls outside complete recorded input quanta')
  }
  return pcm.input.subarray(start, end)
}

export function playbackInterval(events: unknown) {
  if (!Array.isArray(events)) throw new Error('Audio render events are missing')
  const start = events.findLast(event => event?.source === 'main' && event.direction === 'post' && event.type === 'start')
  if (!start || typeof start.burstId !== 'string') throw new Error('Audio playback boundaries are missing')
  const same = (event: Record<string, unknown>) => {
    const cursor = event.cursor as { incarnation?: string; burstId?: string } | undefined
    return cursor && `${cursor.incarnation}:${cursor.burstId}` === start.burstId
  }
  const consumed = events.filter((event, index) => index > events.indexOf(start) && event?.source === 'worklet'
    && event.type === 'played' && same(event))
  const end = consumed.find(event => event.frame === false), frames = consumed.filter(event => event.frame === true)
  if (!end || !frames.length || end.cursor.finalNextSequence !== frames.length
    || frames.some((event, i) => event.cursor.nextSequence !== i + 1 || !Number.isSafeInteger(event.renderFrame)
      || event.renderFrame < 960 || (i > 0 && event.renderFrame - frames[i - 1]!.renderFrame < 960))
    || consumed.at(-1) !== end || end.renderFrame < frames.at(-1)!.renderFrame) {
    throw new Error('Audio playback boundaries or complete consumption are missing')
  }
  return [frames[0]!.renderFrame - 960, frames.at(-1)!.renderFrame] as const
}

function captureInterval(events: unknown) {
  if (!Array.isArray(events)) throw new Error('Audio render events are missing')
  const start = events.findLast(event => event?.source === 'worklet' && event.type === 'capture_started')
  const end = events.find((event, index) => index > events.indexOf(start) && event?.source === 'worklet'
    && event.type === 'stopped' && event.requestId === start?.requestId)
  if (!start || !end || typeof start.requestId !== 'string' || !Number.isSafeInteger(start.renderFrame)
    || !Number.isSafeInteger(end.renderFrame) || start.renderFrame >= end.renderFrame) {
    throw new Error('Audio capture boundaries are missing')
  }
  return [start.renderFrame, end.renderFrame] as const
}

export function actualRenderSignal(sender: AudioEvidence, receiver: AudioEvidence) {
  const sent = renderPcm(sender), played = renderPcm(receiver)
  const [captureStart, captureStop] = captureInterval(sender.events)
  const [playbackStart, playbackStop] = playbackInterval(receiver.events)
  return {
    source: renderInterval(sent, captureStart, captureStop, 'input'),
    received: renderInterval(played, playbackStart, playbackStop, 'output'),
  }
}

interface Probe {
  sentFrames: number
  beforeGrant: number
  played: number
  ended: number
  stopped: boolean
  playing: boolean
  rms: () => number
  microphone: () => { enabled: boolean; state: string } | null
  context: () => string
  pcm: () => Promise<{ input: string; output: string }>
  resetPcm: () => Promise<void>
  evidence: () => Promise<AudioEvidence>
  playbackHeld: () => boolean
  releasePlayback: () => void
  note: (type: string, values?: Record<string, unknown>) => void
  stimulusFinished?: boolean
}
declare global { interface Window { audioProbe: Probe } }

export async function observeAudio(page: Page, detailed = false, holdPlayback = false, sampleWitness = false,
  stimulus?: Float32Array, mounted = false) {
  if (detailed) {
    // Recovery runs before the audio project and needs the same served observer.
    const directory = process.env.ZENPTT_WEB_AUDIO_DIRECTORY
    if (directory) {
      const target = resolve(directory, 'audio-render-probe.js')
      if (!existsSync(target)) writeFileSync(target, audioRenderProbeSource, { flag: 'wx' })
      if (readFileSync(target, 'utf8') !== audioRenderProbeSource) throw new Error('Unexpected mounted audio probe')
    } else if (!mounted) {
      await page.route(url => url.pathname === audioRenderProbeUrl,
        route => route.fulfill({ contentType: 'text/javascript', body: audioRenderProbeSource }))
    }
  }

  await page.addInitScript(({ detailed, renderProbeUrl, holdPlayback, sampleWitness, stimulus }) => {
    const startupErrors: { phase: string; error: string }[] = []
    const failed = (phase: string, error: unknown) => {
      if (detailed && startupErrors.length < 20) startupErrors.push({ phase, error: String(error) })
      return error
    }
    const probe: Probe = {
      sentFrames: 0, beforeGrant: 0, played: 0, ended: 0, stopped: false, playing: false,
      rms: () => 0, microphone: () => null, context: () => '',
      pcm: async () => ({ input: '', output: '' }), resetPcm: async () => {},
      evidence: async () => ({ available: false, collectionError: 'Audio worklet was not created', startupErrors }),
      playbackHeld: () => false, releasePlayback: () => {}, note: () => {},
    }
    window.audioProbe = probe
    const events: Record<string, unknown>[] = []
    let droppedEvents = 0
    const record = (event: Record<string, unknown>) => {
      if (!detailed) return
      if (events.length < 10000) events.push({ ordinal: events.length + 1, observedAt: performance.now(), ...event })
      else droppedEvents++
    }
    probe.note = (type, values = {}) => record({ source: 'observer', type, ...values })
    let socketSequence = 0, nodeSequence = 0, holding = holdPlayback
    const held: { port: MessagePort; post: MessagePort['postMessage']; message: Record<string, unknown>;
      rest: unknown[]; fields: Record<string, unknown> }[] = []
    const playbackFields = (message: Record<string, unknown>) => ({ type: message.type,
      cursor: message.cursor ? structuredClone(message.cursor) : null, epoch: message.epoch ?? null,
      burstId: message.burstId ?? null, packet: message.packet ? Array.from(message.packet as Uint8Array) : null })
    probe.playbackHeld = () => held.some(row => row.message.type === 'frame') && held.some(row => row.message.type === 'end')
    probe.releasePlayback = () => {
      if (!holding || !probe.playbackHeld()) throw new Error('No original accepted playback to release')
      holding = false
      record({ source: 'observer', type: 'release_accepted', count: held.length })
      for (const row of held.splice(0)) {
        const fields = playbackFields(row.message)
        const original = { ...row.fields }; delete original.nodeId
        if (JSON.stringify(fields) !== JSON.stringify(original)) throw new Error('Accepted playback command changed')
        record({ source: 'main', direction: 'release', ...row.fields })
        Reflect.apply(row.post, row.port, [row.message, ...row.rest])
        record({ source: 'main', direction: 'release_return', ...row.fields })
      }
    }
    const transport = (direction: string, data: unknown, socketId: number) => {
      if (!detailed) return
      if (data instanceof ArrayBuffer && data.byteLength >= 24) {
        const view = new DataView(data)
        record({ source: 'websocket', direction, socketId, type: 'media', bytes: Array.from(new Uint8Array(data)),
          burstIdHex: Array.from(new Uint8Array(data, 2, 16), value => value.toString(16).padStart(2, '0')).join(''),
          firstSequence: view.getUint32(18), frames: view.getUint16(22), version: view.getUint8(0) })
      } else if (typeof data === 'string') {
        const message = JSON.parse(data)
        if (['snapshot', 'channel_state', 'listen', 'resume_ok', 'ptt_request', 'ptt_cancel', 'ptt_granted', 'ptt_denied', 'ptt_ended', 'burst_end', 'burst_started', 'burst_sealed', 'audio_rejected'].includes(message.type)) {
          // Select fields explicitly: snapshots include resume credentials.
          record({ source: 'websocket', direction, socketId, type: message.type, requestSeq: message.request_seq,
            burstId: message.burst_id, burstIndex: message.burst_index, finalNextSequence: message.final_next_sequence,
            incarnation: message.channel_incarnation_id, memberId: message.member_id, audioPolicy: message.audio_policy,
            participantCount: message.participant_count,
            nextSequence: message.next_sequence, state: message.state, reason: message.reason, result: message.result,
            firstSequence: message.first_sequence, releaseReason: message.release_reason })
        }
      }
    }
    const Socket = window.WebSocket
    window.WebSocket = class extends Socket {
      private granted = false
      private socketId = ++socketSequence
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols)
        this.addEventListener('open', () => record({ source: 'websocket', direction: 'open', type: 'socket',
          socketId: this.socketId, url: this.url, protocol: this.protocol }))
        this.addEventListener('message', event => {
          transport('receive', event.data, this.socketId)
          if (typeof event.data !== 'string') return
          const message = JSON.parse(event.data) as { type: string }
          if (message.type === 'ptt_granted') this.granted = true
          if (message.type === 'ptt_ended') this.granted = false
        })
      }
      send(data: Parameters<WebSocket['send']>[0]) {
        transport('send', data, this.socketId)
        if (typeof data !== 'string') {
          if (data instanceof ArrayBuffer) probe.sentFrames += new DataView(data).getUint16(22)
          if (!this.granted) probe.beforeGrant++
        }
        super.send(data)
        transport('send_return', data, this.socketId)
      }
    }
    const Context = window.AudioContext
    if (detailed) {
      const getUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices)
      navigator.mediaDevices.getUserMedia = constraints => getUserMedia(constraints)
        .catch(error => { throw failed('microphone', error) })
    }
    let merger: ChannelMergerNode
    let createDestination: () => MediaStreamAudioDestinationNode
    window.AudioContext = class extends Context {
      constructor(...args: ConstructorParameters<typeof AudioContext>) {
        super(...args)
        if (stimulus) createDestination = () => this.createMediaStreamDestination()
        if (detailed) {
          const addModule = this.audioWorklet.addModule.bind(this.audioWorklet)
          // A real same-origin module works under hosting CSP. Worklet requests
          // are not intercepted by the page's Playwright network routes.
          const installed = addModule(renderProbeUrl)
          this.audioWorklet.addModule = (moduleURL, options) => installed.then(() => addModule(moduleURL, options))
            .catch(error => { throw failed('worklet-module', error) })
          const resume = this.resume.bind(this)
          this.resume = () => resume().catch(error => { throw failed('context-resume', error) })
        }
      }
      createMediaStreamSource(stream: MediaStream) {
        const track = stream.getAudioTracks()[0]!
        probe.microphone = () => ({ enabled: track.enabled, state: track.readyState })
        probe.context = () => this.state
        const source = super.createMediaStreamSource(stream)
        source.connect(merger, 0, 0)
        return source
      }
    }
    if (stimulus) {
      navigator.mediaDevices.getUserMedia = async () => {
        const destination = createDestination()
        const context = destination.context
        const track = destination.stream.getAudioTracks()[0]!
        const enabled = Object.getOwnPropertyDescriptor(MediaStreamTrack.prototype, 'enabled')!
        Object.defineProperty(track, 'enabled', {
          get: () => enabled.get!.call(track),
          set: (value: boolean) => {
            enabled.set!.call(track, value)
            if (!value) return
            const source = context.createBufferSource()
            const buffer = context.createBuffer(1, stimulus.length, 48000)
            buffer.getChannelData(0).set(stimulus)
            source.buffer = buffer
            source.connect(destination)
            source.onended = () => { probe.stimulusFinished = true }
            source.start()
          },
        })
        return destination.stream
      }
    }
    const Worklet = window.AudioWorkletNode
    window.AudioWorkletNode = class extends Worklet {
      constructor(...args: ConstructorParameters<typeof AudioWorkletNode>) {
        if (sampleWitness && args[1] === 'zenptt-audio') {
          if (args[2]?.numberOfInputs !== 1) throw Error('Expected one product microphone input')
          args[2] = { ...args[2], numberOfInputs: 2 }
        }
        try { super(...args) }
        catch (error) { throw failed('worklet-node', error) }
        if (sampleWitness && args[1] === 'zenptt-audio') {
          const context = args[0]
          const source = context.createBufferSource()
          const buffer = context.createBuffer(1, context.sampleRate * 30, context.sampleRate)
          const timeline = buffer.getChannelData(0)
          for (let i = 0; i < timeline.length; i++) timeline[i] = i + 1
          source.buffer = buffer
          source.connect(this, 0, 1)
          source.start()
        }
        this.addEventListener('processorerror', () => failed('processor', 'AudioWorklet processorerror'))
        const nodeId = ++nodeSequence, port = this.port, post = port.postMessage
        port.postMessage = function (message: Record<string, unknown>, ...rest: unknown[]) {
          if (!['start', 'frame', 'end', 'reset'].includes(String(message.type))) return Reflect.apply(post, this, [message, ...rest])
          const fields = { ...playbackFields(message), nodeId }
          record({ source: 'main', direction: 'post', ...fields })
          if (holding) {
            if (held.length >= 512) throw new Error('Accepted playback observer capacity exceeded')
            held.push({ port: this, post, message, rest, fields })
          } else Reflect.apply(post, this, [message, ...rest])
          record({ source: 'main', direction: 'post_return', ...fields })
          if (holding && message.type === 'end') Promise.resolve().then(() => probe.note('accepted_ready'))
        }
        // The silent PCM tap observes input/output without replacing worklet rendering.
        const tap = args[0].createScriptProcessor(1024, 2, 1)
        merger = args[0].createChannelMerger(2)
        merger.connect(tap)
        tap.connect(args[0].destination)
        this.connect(merger, 0, 1)
        let input: number[] = [], output: number[] = []
        let blocks: Record<string, number>[] = [], reads: Record<string, number>[] = []
        let resetContextTime = args[0].currentTime, truncated = false
        tap.onaudioprocess = event => {
          if (input.length >= args[0].sampleRate * 180) { truncated = true; return }
          if (detailed) blocks.push({ offset: input.length, samples: event.inputBuffer.length,
            playbackTime: event.playbackTime, contextTime: args[0].currentTime, observedAt: performance.now() })
          input.push(...event.inputBuffer.getChannelData(0))
          output.push(...event.inputBuffer.getChannelData(1))
        }
        const pack = (values: number[]) => {
          const bytes = new Uint8Array(Float32Array.from(values).buffer)
          let binary = ''
          for (let offset = 0; offset < bytes.length; offset += 8192) {
            binary += String.fromCharCode(...bytes.subarray(offset, offset + 8192))
          }
          return btoa(binary)
        }
        probe.pcm = async () => {
          if (detailed) reads.push({ inputSamples: input.length, outputSamples: output.length,
            contextTime: args[0].currentTime, observedAt: performance.now() })
          return { input: pack(input), output: pack(output) }
        }
        probe.resetPcm = async () => {
          input = []; output = []; blocks = []; reads = []; truncated = false
          resetContextTime = args[0].currentTime
        }
        let snapshotId = 0
        probe.evidence = async () => {
          const id = ++snapshotId
          const render = await new Promise<Record<string, unknown>>((resolve, reject) => {
            const receive = (event: MessageEvent) => {
              if (event.data?.type !== 'test_audio_snapshot' || event.data.id !== id) return
              clearTimeout(deadline)
              this.port.removeEventListener('message', receive)
              try {
                const { input: renderInput, output: renderOutput, ...metadata } = event.data
                resolve({ available: true, ...metadata, input: pack(Array.from(renderInput)), output: pack(Array.from(renderOutput)) })
              } catch (cause) { reject(cause) }
            }
            const deadline = setTimeout(() => {
              this.port.removeEventListener('message', receive)
              reject(new Error('Audio render evidence did not acknowledge its snapshot'))
            }, 2000)
            this.port.addEventListener('message', receive)
            this.port.postMessage({ type: 'test_audio_snapshot', id })
          }).catch(cause => ({ available: false, error: String(cause) }) as Record<string, unknown>)
          return { available: true, startupErrors, formatVersion: 1, nodes: nodeSequence, pageId: performance.timeOrigin,
            origin: location.origin, pageUrl: location.href,
            collectionError: !render.available || render.truncated || truncated || droppedEvents
              ? 'Audio evidence is incomplete; see render/tap/event metadata' : null,
            sampleRate: args[0].sampleRate,
            pcmFormat: 'base64 little-endian float32 mono; offsets and renderFrame are samples',
            render, tap: { resetContextTime, blocks, reads, truncated, input: pack(input), output: pack(output) },
            events, droppedEvents, counters: { sentFrames: probe.sentFrames, played: probe.played, ended: probe.ended } }
        }
        const analyser = args[0].createAnalyser()
        this.connect(analyser)
        const pcm = new Float32Array(analyser.fftSize)
        probe.rms = () => {
          analyser.getFloatTimeDomainData(pcm)
          return Math.sqrt(pcm.reduce((sum, sample) => sum + sample * sample, 0) / pcm.length)
        }
        this.port.addEventListener('message', event => {
          if (event.data.type === 'test_audio_snapshot') return
          const { packet, samples, ...metadata } = event.data
          record({ source: 'worklet', nodeId, ...metadata, ...(packet ? { packetBytes: packet.length } : {}), ...(samples ? { captureSamples: samples.length } : {}) })
          const reply = event.data as { type: string; frame?: boolean; active?: boolean }
          if (reply.type === 'played' && reply.frame) probe.played++
          if (reply.type === 'played' && !reply.frame) probe.ended++
          if (reply.type === 'playback') probe.playing = reply.active!
          if (reply.type === 'stopped') probe.stopped = true
          if (reply.type === 'capture_started') probe.stopped = false
        })
      }
    }
  }, { detailed, renderProbeUrl: audioRenderProbeUrl, holdPlayback, sampleWitness,
    stimulus: stimulus && Array.from(stimulus) })
}

