// Cross-checks WASM Opus against an independent native encoder/decoder using deterministic PCM.
import { readFileSync, writeFileSync, mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { execFileSync } from 'node:child_process'
import { describe, expect, it } from 'vitest'
import { OpusCodec } from '../src/audio/OpusCodec'

const module = new WebAssembly.Module(readFileSync(new URL('../src/generated/opus.wasm', import.meta.url)))
const native = process.env.NATIVE_OPUS
if (!native) throw new Error('Run codec verification in the pinned Linux container (NATIVE_OPUS is required).')
const source = Float32Array.from({ length: 16000 }, (_, i) => 0.35 * Math.sin(2 * Math.PI * 440 * i / 16000) + 0.1 * Math.sin(2 * Math.PI * 1100 * i / 16000))
function unpack(bytes: Uint8Array): Uint8Array[] {
  const packets: Uint8Array[] = []
  for (let offset = 0; offset < bytes.length;) {
    const size = bytes[offset]! + (bytes[offset + 1]! << 8)
    packets.push(bytes.slice(offset + 2, offset + 2 + size))
    offset += size + 2
  }
  return packets
}
function pack(packets: Uint8Array[]) {
  return Buffer.concat(packets.flatMap(packet => [Buffer.from([packet.length & 255, packet.length >> 8]), Buffer.from(packet)]))
}
function floats(bytes: Uint8Array) {
  return new Float32Array(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength))
}
function verifySignal(pcm: Float32Array) {
  expect(pcm).toHaveLength(48000)
  expect(pcm.every(Number.isFinite)).toBe(true)
  // Over one second both carriers span whole cycles, including any phase shift.
  const energy = pcm.reduce((sum, v) => sum + v * v, 0)
  const tones = [440, 1100].map(hz => {
    let real = 0, imag = 0
    pcm.forEach((v, i) => {
      const phase = 2 * Math.PI * hz * i / 48000
      real += v * Math.cos(phase)
      imag += v * Math.sin(phase)
    })
    return 2 * (real * real + imag * imag) / pcm.length
  })
  const residual = energy - tones[0]! - tones[1]!
  expect(Math.min(...tones)).toBeGreaterThan(Math.max(0, residual))
}

describe('WASM and independent native libopus interoperability', () => {
  it('cross-decodes both encoders and agrees with native output', () => {
    const directory = mkdtempSync(join(tmpdir(), 'zenptt-opus-'))
    try {
      const input = join(directory, 'input.f32'), encoded = join(directory, 'native.packets'), decoded = join(directory, 'decoded.f32')
      writeFileSync(input, new Uint8Array(source.buffer))
      execFileSync(native!, ['encode', input, encoded])
      const nativePackets = unpack(readFileSync(encoded))
      expect(nativePackets).toHaveLength(50)
      const decoder = new OpusCodec(module)
      const wasmDecoded = Float32Array.from(nativePackets.flatMap(packet => Array.from(decoder.decode(packet))))
      verifySignal(wasmDecoded)
      execFileSync(native!, ['decode', encoded, decoded])
      const nativeDecoded = floats(readFileSync(decoded))
      expect(nativeDecoded).toHaveLength(wasmDecoded.length)
      const comparisonFiles = [nativeDecoded, wasmDecoded].map((pcm, index) => {
        const path = join(directory, `decoder-${index}.s16le`)
        // opus_compare reads its reference as stereo even for a mono candidate.
        const channels = index === 0 ? 2 : 1
        const samples = Buffer.alloc(pcm.length * channels * 2)
        pcm.forEach((v, i) => {
          const sample = Math.max(-32768, Math.min(32767, Math.round(v * 32768)))
          for (let ch = 0; ch < channels; ch++) samples.writeInt16LE(sample, (i * channels + ch) * 2)
        })
        writeFileSync(path, samples)
        return path
      })
      execFileSync(join(dirname(native!), 'opus_compare'), comparisonFiles)

      const encoder = new OpusCodec(module)
      const packets: Uint8Array[] = []
      for (let i = 0; i < source.length; i += 320) packets.push(encoder.encode(source.subarray(i, i + 320)))
      expect(packets.every(packet => packet.length > 0 && packet.length <= 1275)).toBe(true)
      expect(packets).toHaveLength(source.length / 320)
      writeFileSync(encoded, pack(packets))
      execFileSync(native!, ['decode', encoded, decoded])
      verifySignal(floats(readFileSync(decoded)))
      encoder.resetEncoder()
      expect(encoder.encode(source.subarray(0, 320))).toEqual(packets[0])
      decoder.resetDecoder()
      expect(decoder.decode(nativePackets[0]!)).toEqual(wasmDecoded.subarray(0, 960))
      expect(decoder.decode(null)).toHaveLength(960)
      expect(() => decoder.decode(new Uint8Array([255]))).toThrow()
    } finally { rmSync(directory, { recursive: true, force: true }) }
  })
})
