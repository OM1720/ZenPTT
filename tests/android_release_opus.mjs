// Verify the emulator HAL's 300 Hz source in captured v5 Opus packets.
import assert from 'node:assert/strict'
import { createHash, randomInt } from 'node:crypto'
import { readFileSync, statSync, writeFileSync } from 'node:fs'

const captureRate = 16000
const playbackRate = 48000
const captureFrame = 320
const playbackFrame = 960
const maxFrames = 3000
const maxPacket = 1275
const frequency = 300
const windowSamples = playbackRate / 10
const minWindows = 6
const minRms = 0.003
const minToneFraction = 0.60
const minMatchingFraction = 0.80
const minFrames = (minWindows + 2) * windowSamples / playbackFrame

const sha = bytes => createHash('sha256').update(bytes).digest('hex')

function openCodec(wasm) {
  const unavailable = () => { throw new Error('Unexpected Opus host call') }
  const { exports } = new WebAssembly.Instance(new WebAssembly.Module(wasm), {
    wasi_snapshot_preview1: { fd_close: unavailable, fd_write: unavailable, fd_seek: unavailable },
  })
  exports._initialize()
  assert.equal(exports.zen_init(), 0, 'Opus initialization failed')
  return exports
}

function decode(codec, packets) {
  assert(Array.isArray(packets) && packets.length > 0 && packets.length <= maxFrames, 'Invalid packet count')
  assert.equal(codec.zen_decoder_reset(), 0)
  const compressed = new Uint8Array(codec.memory.buffer, codec.zen_packet(), maxPacket)
  const decoded = new Float32Array(codec.memory.buffer, codec.zen_output(), playbackFrame)
  const pcm = Buffer.alloc(packets.length * playbackFrame * 2)
  let offset = 0
  for (const [seq, hex] of packets.entries()) {
    assert(typeof hex === 'string' && hex.length > 0 && hex.length <= 2 * maxPacket &&
      hex.length % 2 === 0 && /^[\da-f]+$/i.test(hex), `Invalid packet bytes at sequence ${seq}`)
    const bytes = Buffer.from(hex, 'hex')
    compressed.set(bytes)
    assert.equal(codec.zen_decode(bytes.length), playbackFrame, `Invalid mono 20 ms Opus packet at sequence ${seq}`)
    for (const sample of decoded) {
      assert(Number.isFinite(sample), `Non-finite PCM at sequence ${seq}`)
      pcm.writeInt16LE(Math.max(-32768, Math.min(32767, Math.round(sample * 32768))), offset)
      offset += 2
    }
  }
  return pcm
}

function measure(pcm, start, count, hz = frequency) {
  let energy = 0, real = 0, imag = 0
  for (let i = 0; i < count; i++) {
    const sample = pcm.readInt16LE((start + i) * 2) / 32768
    const phase = 2 * Math.PI * hz * i / playbackRate
    energy += sample * sample
    real += sample * Math.cos(phase)
    imag += sample * Math.sin(phase)
  }
  return {
    rms: Math.sqrt(energy / count),
    tone_fraction: energy ? 2 * (real * real + imag * imag) / (count * energy) : 0,
  }
}

function analyzeCoherence(pcm) {
  const windows = []
  // Exclude the first and last 100 ms for capture startup and codec tail.
  for (let start = windowSamples; start + windowSamples <= pcm.length / 2 - windowSamples; start += windowSamples) {
    windows.push({ start_sample: start, ...measure(pcm, start, windowSamples) })
  }
  const matching = windows.filter(w => w.rms >= minRms && w.tone_fraction >= minToneFraction).length
  return {
    passed: windows.length >= minWindows && matching >= Math.ceil(minMatchingFraction * windows.length),
    expected_hz: frequency, window_samples: windowSamples, minimum_windows: minWindows,
    minimum_rms: minRms, minimum_tone_fraction: minToneFraction, minimum_matching_fraction: minMatchingFraction,
    matching_windows: matching, total_windows: windows.length, windows,
  }
}

function analyzeTone(pcm) {
  const half = playbackFrame / 2
  const frames = pcm.length / (playbackFrame * 2)
  const failed = []
  let lowestRms = Infinity, weakestTone = Infinity
  for (let seq = 0; seq < frames; seq++) {
    // Each half-frame contains three 300 Hz cycles. A phase change inside one
    // half must not cancel the projection of the other half. Both must be audible.
    const first = measure(pcm, seq * playbackFrame, half)
    const second = measure(pcm, seq * playbackFrame + half, half)
    const rms = Math.min(first.rms, second.rms)
    const tone = Math.max(first.tone_fraction, second.tone_fraction)
    lowestRms = Math.min(lowestRms, rms)
    weakestTone = Math.min(weakestTone, tone)
    if (rms < minRms || tone < minToneFraction) failed.push(seq)
  }
  return {
    passed: frames >= minFrames && failed.length === 0, expected_hz: frequency,
    half_frame_samples: half, minimum_frames: minFrames, minimum_rms: minRms, minimum_tone_fraction: minToneFraction,
    matching_frames: frames - failed.length, total_frames: frames, failed_sequences: failed,
    lowest_half_frame_rms: lowestRms, weakest_best_half_tone_fraction: weakestTone,
  }
}

function control(codec, hz, alternatePhase = false) {
  assert.equal(codec.zen_encoder_reset(), 0)
  const input = new Float32Array(codec.memory.buffer, codec.zen_input(), captureFrame)
  const compressed = new Uint8Array(codec.memory.buffer, codec.zen_packet(), maxPacket)
  const packets = []
  for (let frame = 0; frame < 60; frame++) {
    for (let i = 0; i < input.length; i++) {
      const sign = alternatePhase && frame % 2 === 1 ? -1 : 1
      const amplitude = sign * Math.sin(2 * Math.PI * hz * (frame * input.length + i) / captureRate)
      input[i] = Math.min(32767, Math.max(-32768, Math.round(32768 * amplitude))) / 32768
    }
    const size = codec.zen_encode()
    assert(size > 0 && size <= maxPacket, 'Control encoding failed')
    packets.push(Buffer.from(compressed.subarray(0, size)).toString('hex'))
  }
  return packets
}

function verify(pcm) {
  const sourceTone = analyzeTone(pcm)
  return { passed: sourceTone.passed, source_tone: sourceTone, phase_coherence: analyzeCoherence(pcm) }
}

// Twelve voiced frames and four silent ones per symbol leave interior windows
// for a mixer recording that can begin at any sample offset.
const tones = [650, 900, 1100, 1450, 1650, 1950, 2250, 2550]

function challenge(codec, frequencies) {
  const input = new Float32Array(codec.memory.buffer, codec.zen_input(), captureFrame)
  const output = Buffer.from(codec.memory.buffer, codec.zen_packet(), maxPacket)
  const packets = []
  assert.equal(codec.zen_encoder_reset(), 0)
  for (const hz of frequencies) {
    for (let frame = 0; frame < 16; frame++) {
      for (let i = 0; i < input.length; i++) {
        input[i] = frame < 12 ? 0.23 * Math.sin(2 * Math.PI * hz * (frame * captureFrame + i) / captureRate) : 0
      }
      const size = codec.zen_encode()
      assert(size > 0 && size <= maxPacket)
      packets.push(output.subarray(0, size).toString('hex'))
    }
  }
  return packets
}

function locatePlayback(pcm, frequencies) {
  assert(pcm.length > 0 && pcm.length % 2 === 0 && pcm.length <= 45 * playbackRate * 2)
  assert(frequencies.length === 5 && new Set(frequencies).size === 5 && frequencies.every(hz => tones.includes(hz)))
  const labels = []
  for (let start = 0; start + playbackFrame <= pcm.length / 2; start += playbackFrame) {
    labels.push(frequencies.find(hz => {
      const value = measure(pcm, start, playbackFrame, hz)
      return value.rms >= 30 / 32768 && value.tone_fraction >= 0.64
    }))
  }
  for (let start = 0; start + 16 * (frequencies.length - 1) + 10 <= labels.length; start++) {
    const matching = frequencies.map((hz, index) => {
      const interior = start + 16 * index + 2
      return labels.slice(interior, interior + 8).filter(value => value === hz).length
    })
    if (matching.every(count => count >= 7)) return { passed: true, start_sample: start * playbackFrame, matching_windows: matching }
  }
  return { passed: false }
}

try {
  const args = process.argv.slice(2)
  const selfTest = args[0] === '--self-test'
  if (args.length !== (selfTest ? 2 : 3)) throw new Error('Unexpected Opus verifier arguments')
  if (args[0] === '--challenge') {
    const available = [...tones], frequencies = []
    while (frequencies.length < 5) frequencies.push(available.splice(randomInt(available.length), 1)[0])
    const packets = challenge(openCodec(readFileSync(args[1])), frequencies)
    writeFileSync(args[2], JSON.stringify({ frequencies_hz: frequencies, packets }), { flag: 'wx' })
  } else if (args[0] === '--playback') {
    const { frequencies_hz } = JSON.parse(readFileSync(args[1]))
    assert(statSync(args[2]).size <= 45 * playbackRate * 2)
    const result = locatePlayback(readFileSync(args[2]), frequencies_hz)
    console.log(JSON.stringify({ ...result, frequencies_hz }))
    if (!result.passed) process.exitCode = 1
  } else if (selfTest) {
    const wasm = readFileSync(args[1]), codec = openCodec(wasm)
    const tone = control(codec, frequency), quiet = control(codec, 0), other = control(codec, 350)
    const corrupt = [...tone]
    const middle = Math.floor(corrupt.length / 2)
    corrupt[middle] = quiet[middle]
    const check = packets => verify(decode(codec, packets))
    const positive = check(tone), silence = check(quiet), wrongTone = check(other), corruptMiddle = check(corrupt)
    const phaseChanges = check(control(codec, frequency, true))
    assert(positive.passed && positive.phase_coherence.passed)
    assert(phaseChanges.passed && !phaseChanges.phase_coherence.passed)
    assert(!silence.passed && !silence.phase_coherence.passed && !wrongTone.passed && !wrongTone.phase_coherence.passed)
    assert(!corruptMiddle.passed && corruptMiddle.source_tone.failed_sequences.includes(middle))
    const frequencies = tones.slice(0, 5)
    const stimulus = decode(codec, challenge(codec, frequencies))
    const playback = locatePlayback(stimulus, frequencies)
    assert(playback.passed && !locatePlayback(stimulus, frequencies.toReversed()).passed)
    assert(!locatePlayback(Buffer.alloc(stimulus.length), frequencies).passed)
    console.log(JSON.stringify({ passed: true, wasm_sha256: sha(wasm), positive, silence, wrong_tone: wrongTone,
      corrupt_middle: corruptMiddle, alternating_phase: phaseChanges, playback }))
  } else {
    const wasm = readFileSync(args[0]), codec = openCodec(wasm)
    const [, packetPath, outputPath] = args
    assert(statSync(packetPath).size <= maxFrames * (2 * maxPacket + 32), 'Packet input exceeds the burst limit')
    const bytes = readFileSync(packetPath)
    const packets = JSON.parse(bytes)
    const pcm = decode(codec, packets)
    writeFileSync(outputPath, pcm, { flag: 'wx' })
    const result = verify(pcm)
    console.log(JSON.stringify({ ...result, wasm_sha256: sha(wasm), packets_sha256: sha(bytes),
      pcm_sha256: sha(pcm), pcm_format: 's16le/48000/mono', frames: packets.length, samples: pcm.length / 2 }))
    if (!result.passed) process.exitCode = 1
  }
} catch (error) {
  console.log(JSON.stringify({ passed: false, error: error.message }))
  process.exitCode = 1
}
