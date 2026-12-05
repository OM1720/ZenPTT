// Independent literals exercise the production parser in both directions.
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { audioPolicy, decodeMedia, encodeControl, encodeMedia, normalizeChannel, parseControl, parseWireControl, SUBPROTOCOL } from './protocol'
import type { ClientControl } from './protocol'
const read = (name: string) => JSON.parse(readFileSync(new URL(`../fixtures/protocol-v5/${name}.json`, import.meta.url), 'utf8'))
const normalized = (value: unknown) => JSON.parse(JSON.stringify(value, (_k, v) => typeof v === 'bigint' ? Number(v) : v))
interface ControlCase { id: string; raw: string; direction: 'client' | 'server'; accept: boolean; expected: unknown }
interface BinaryCase { id: string; hex: string; expected_direction: number; max_frames: number; accept: boolean;
  expected?: { burst_id: string; first_sequence: number; frames: { source_timestamp_ms: number; payload_hex: string }[] } }
describe('v5 raw controls', () => {
  for (const c of read('controls') as ControlCase[]) it(c.id, () => {
    if (!c.accept) expect(() => parseWireControl(c.raw, c.direction)).toThrow('Invalid server message')
    else {
      const actual = parseWireControl(c.raw, c.direction)
      expect(normalized(actual)).toEqual(c.expected)
      if (c.direction === 'client') expect(JSON.parse(encodeControl(actual as ClientControl))).toEqual(c.expected)
    }
  })
})
describe('v5 literal binary', () => {
  for (const c of read('binary') as BinaryCase[]) it(c.id, () => {
    const bytes = new Uint8Array(Buffer.from(c.hex, 'hex'))
    if (!c.accept) expect(() => decodeMedia(bytes, c.expected_direction, c.max_frames)).toThrow()
    else {
      const expected = { burstId: c.expected!.burst_id, firstSequence: c.expected!.first_sequence,
        frames: c.expected!.frames.map(f => ({ sourceTimestampMs: f.source_timestamp_ms, payload: new Uint8Array(Buffer.from(f.payload_hex, 'hex')) })) }
      expect(decodeMedia(bytes, c.expected_direction, c.max_frames)).toEqual(expected)
      expect(encodeMedia(c.expected_direction, expected, c.max_frames)).toEqual(bytes)
      const padded = new Uint8Array(bytes.length + 7); padded.set(bytes, 3)
      expect(decodeMedia(padded.subarray(3, 3 + bytes.length), c.expected_direction, c.max_frames)).toEqual(expected)
    }
  })
  // Literal expansions from the reviewed boundary recipes; no production encoder oracle.
  for (const [id, count, sizes, accept] of [
    ['binary.count_51_full', 51, Array(51).fill(1), false], ['binary.count_50', 50, Array(50).fill(1), true],
    ['binary.packet_1275', 1, [1275], true], ['binary.packet_1276', 1, [1276], false],
    ['binary.bytes_4096', 4, [1275, 1275, 1275, 207], true], ['binary.bytes_4097', 4, [1275, 1275, 1275, 208], false],
  ] as [string, number, number[], boolean][]) it(id, () => {
    const header = Buffer.from('050100112233445566778899aabbccddeeff000000000000', 'hex'); header.writeUInt16BE(count, 22)
    const entries = sizes.map((size, i) => { const h = Buffer.alloc(10); h.writeUInt16BE(size, 8); return Buffer.concat([h, Buffer.alloc(size, i === 3 ? 0xbb : 0xaa)]) })
    const bytes = new Uint8Array(Buffer.concat([header, ...entries]))
    if (accept) expect(decodeMedia(bytes, 1).frames).toHaveLength(count)
    else expect(() => decodeMedia(bytes, 1)).toThrow()
  })
})
it('normalizes channels without trimming whitespace and preserves the six policy fields', () => {
  expect(SUBPROTOCOL).toBe('zenptt.v5')
  expect(normalizeChannel('room.1')).toBe('ROOM.1'); expect(normalizeChannel('echo')).toBe('ECHO')
  for (const value of ['', ' ROOM1', 'ROOM1 ', 'ROOM1\n', 'ROOM..1', '.ROOM', 'A'.repeat(257)]) expect(() => normalizeChannel(value)).toThrow()
  const p = read('policy'); expect(audioPolicy(p)).toEqual(p); expect(Object.isFrozen(audioPolicy(p))).toBe(true)
  expect(audioPolicy({ ...p, audio_lifetime_ms: 5001, group_frames: 1, max_burst_ms: 20 }).max_burst_ms).toBe(20)
})
it('rejects every truncation, unsafe public error and oversized UTF-8 input', () => {
  const c = (read('binary') as BinaryCase[]).find(c => c.id === 'binary.downlink.literal')!
  const bytes = new Uint8Array(Buffer.from(c.hex, 'hex'))
  for (let n = 0; n < bytes.length; n++) expect(() => decodeMedia(bytes.slice(0, n))).toThrow()
  expect(() => parseControl(JSON.stringify({ type: 'error', code: 'internal_error', message: 'secret' }))).toThrow()
  expect(() => parseControl(JSON.stringify({ type: 'error', code: 'internal_error', message: 'é'.repeat(2100) }))).toThrow()
})
