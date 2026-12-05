// Test-only reader: the Docker build context carries verified copies of canonical inputs.
import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { parseControl } from './protocol'

interface Case { id: string; raw: string; hex: string; expected: Record<string, unknown>; expect: Record<string, unknown> }
function cases(name: string): Case[] {
  return JSON.parse(readFileSync(new URL(`../fixtures/protocol-v5/${name}.json`, import.meta.url), 'utf8')) as Case[]
}
function fixture(name: string, id: string): Case {
  const result = cases(name).find(value => value.id === id)
  if (!result) throw new Error(`Missing fixture: ${id}`)
  return result
}

describe('v5 fixture reader infrastructure', () => {
  it('calls the existing production parser and detects a wrong expected field', () => {
    const item = fixture('controls', 'server.burst_started.valid')
    const actual = parseControl(item.raw)
    expect(actual).toEqual(item.expected)
    expect(() => expect(actual).toEqual({ ...item.expected, burst_index: 1 })).toThrow()
    expect(() => parseControl(fixture('controls', 'server.burst_started.duplicate').raw)).toThrow()
  })
  it('preserves raw duplicate keys and literal binary byte order', () => {
    expect(fixture('controls', 'raw.escaped_duplicate').raw).toContain('\\u0069d')
    const bytes = Buffer.from(fixture('binary', 'binary.uplink.literal').hex, 'hex')
    expect(bytes.subarray(24, 32).toString('hex')).toBe('0001020304050607')
    expect(() => expect(bytes.subarray(24, 32).reverse().toString('hex')).toBe('0001020304050607')).toThrow()
  })
  it('detects premature custody and duplicate consumption observations', () => {
    const item = fixture('traces', 'custody_prefix')
    expect(() => expect({ ...item.expect, resolved_before_reset: 4 }).toEqual(item.expect)).toThrow()
    const replay = fixture('traces', 'replay_gap_once')
    expect(() => expect({ ...replay.expect, decode_count: 2 }).toEqual(replay.expect)).toThrow()
  })
})
