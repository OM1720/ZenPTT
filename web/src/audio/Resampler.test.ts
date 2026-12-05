// Checks anti-aliasing and identical resampling results across different input block boundaries.
import { describe, expect, it } from 'vitest'
import { Resampler } from './Resampler'

function tone(rate: number, frequency: number) {
  return Float32Array.from({ length: rate }, (_, i) => 0.5 * Math.sin(2 * Math.PI * frequency * i / rate))
}
const rms = (pcm: Float32Array) => Math.sqrt(pcm.reduce((sum, value) => sum + value * value, 0) / pcm.length)

describe('streaming capture resampling', () => {
  it.each([44100, 48000, 96000])('keeps duration and speech-band energy at %i Hz', rate => {
    const input = tone(rate, 700)
    const output = new Resampler(rate, 16000).push(input)
    expect(output.length).toBe(16000)
    const level = rms(output)
    expect(Number.isFinite(level)).toBe(true)
    expect(level).toBeGreaterThan(0)
  })
  it('rejects ultrasonic aliases before decimation', () => {
    const outputRate = 16000
    const ultrasonicHz = 12000
    const foldedHz = outputRate - ultrasonicHz
    const filtered = new Resampler(48000, outputRate).push(tone(48000, ultrasonicHz))
    const inBand = new Resampler(48000, outputRate).push(tone(48000, foldedHz))
    expect(rms(filtered)).toBeLessThan(rms(inBand))
  })
  it('produces identical samples across irregular input block boundaries', () => {
    const input = tone(44100, 500)
    const whole = new Resampler(44100, 16000).push(input)
    const resampler = new Resampler(44100, 16000)
    const blocks: number[] = []
    for (let i = 0; i < input.length; i += 127) blocks.push(...resampler.push(input.subarray(i, i + 127)))
    expect(Float32Array.from(blocks)).toEqual(whole)
  })
})
