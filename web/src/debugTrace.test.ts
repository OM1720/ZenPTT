import { expect, it } from 'vitest'
import { DebugTrace, TRACE_RECORD_LIMIT, TRACE_BYTE_LIMIT, TRACE_IDENTITY_LIMIT } from './debugTrace'
import type { TraceValues } from './debugTrace'
import { verifyDebugTrace } from '../tests/debugTraceEvidence'

const identity = { run: '00000000-0000-4000-8000-000000000001', source: 'unknown', method: 'unknown', build: 'test' }

it('rejects intact-looking omissions, wrong identities and forged consumption order independently', () => {
  const trace = new DebugTrace(); trace.enable(identity)
  trace.record('custody', 1, { action: 'reserve', next: 1 })
  trace.record('custody', 2, { action: 'store', next: 1 })
  trace.record('audio', 3, { action: 'consume', next: 1 })
  trace.close(4)
  const required = [
    { event: 'custody', values: { action: 'reserve', next: 1 } },
    { event: 'custody', values: { action: 'store', next: 1 } },
    { event: 'audio', values: { action: 'consume', next: 1 } },
  ]
  expect(verifyDebugTrace(trace.snapshot(), identity, required)).toBe(true)
  expect(() => verifyDebugTrace(trace.snapshot(), { ...identity, run: 'another' }, required)).toThrow()
  const omit = trace.snapshot()
  omit.records.splice(2, 1)
  omit.records.forEach((record, i) => { record.ordinal = i + 1 })
  omit.status.attempted--; omit.status.written--
  expect(() => verifyDebugTrace(omit, identity, required)).toThrow('Missing ordered')
  const reorder = trace.snapshot()
  ;[reorder.records[1], reorder.records[3]] = [reorder.records[3]!, reorder.records[1]!]
  reorder.records.forEach((record, i) => { record.ordinal = i + 1 })
  expect(() => verifyDebugTrace(reorder, identity, required)).toThrow('Missing ordered')
  const truncated = trace.snapshot(); truncated.records.pop()
  expect(() => verifyDebugTrace(truncated, identity, required)).toThrow()
  const future = trace.snapshot()
  future.records[1] = { ...future.records[1]!, event: 'producer', at: 1, values: { action: 'enqueue', ready: 2 } }
  expect(() => verifyDebugTrace(future, identity, [])).toThrow('producer-ready clock order')
})

it('does no recording while off and binds an immutable segment with exact closure', () => {
  const trace = new DebugTrace()
  trace.record('send', 1, { action: 'call' })
  expect(trace.snapshot().records).toEqual([])
  expect(trace.status().complete).toBe(false)
  trace.enable(identity)
  const values = { next: 3 }
  trace.record('producer', 20, values); values.next = 99
  trace.close(21); trace.close(22)
  const copy = trace.snapshot()
  expect(copy.records.map(r => r.ordinal)).toEqual([1, 2, 3])
  expect(copy.records[1]!.values.next).toBe(3)
  copy.records[1]!.values = { next: 100 }
  expect(trace.snapshot().records[1]!.values.next).toBe(3)
  expect(copy.status).toMatchObject({ complete: true, closed: true, written: 3, attempted: 3 })
})

it('rejects private fields, arbitrary text and invalid clocks without hiding incompleteness', () => {
  const trace = new DebugTrace(); trace.enable(identity)
  const invalid: TraceValues[] = [{ token: 'secret' }, { reason: 'https://private/' }, { bytes: NaN }]
  for (const values of invalid) trace.record('send', 1, values)
  trace.record('clock', -1, {})
  trace.close(2)
  expect(trace.status()).toMatchObject({ rejected: 4, complete: false, attempted: 6, written: 2 })
  expect(trace.snapshot().records.map(r => r.ordinal)).toEqual([1, 6])
  expect(JSON.stringify(trace.snapshot())).not.toContain('secret')
})

it('checks scalar types by field instead of accepting enum strings as counters', () => {
  const trace = new DebugTrace(); trace.enable(identity)
  trace.record('send', 1, { next: 'open' })
  trace.record('audio', 1, { action: true })
  trace.record('audio', 1, { ordinal: null })
  trace.record('audio', 1, { bytes: -1 })
  trace.record('clock', 1, { offset: -2 })
  trace.close(2)
  expect(trace.status()).toMatchObject({ rejected: 4, complete: false, written: 3 })
})

it('keeps the prefix at its finite bound and marks a lost end incomplete', () => {
  const trace = new DebugTrace(); trace.enable(identity)
  for (let i = 0; i < TRACE_RECORD_LIMIT; i++) trace.record('producer', i, { next: i })
  trace.close(TRACE_RECORD_LIMIT)
  expect(trace.status()).toMatchObject({ written: TRACE_RECORD_LIMIT, dropped: 2, complete: false })
  expect(trace.status().bytes).toBeLessThanOrEqual(TRACE_BYTE_LIMIT)
  expect(trace.snapshot().records[0]!.event).toBe('trace_start')
})

it('starts a new segment only on explicit re-enable and rejects unsafe outer identity', () => {
  const trace = new DebugTrace()
  expect(() => trace.enable({ ...identity, build: 'https://secret' })).toThrow()
  trace.enable(identity); const segment = trace.status().segment
  trace.enable(identity); expect(trace.status().segment).toBe(segment)
  trace.close(1); trace.enable(identity)
  expect(trace.status().segment).not.toBe(segment)
  expect(trace.status()).toMatchObject({ complete: false, written: 1 })
})


it('keeps incarnation and burst aliases private, stable and bounded per segment', () => {
  const trace = new DebugTrace(), id = '11111111-2222-4333-8444-555555555555'
  expect(trace.alias('incarnation', id)).toBe(0)
  trace.enable(identity)
  const epoch = trace.alias('incarnation', id), stream = trace.alias('burst', id)
  expect(epoch).toBeGreaterThan(0); expect(stream).not.toBe(epoch)
  expect(trace.alias('incarnation', id)).toBe(epoch)
  trace.record('custody', 1, { action: 'store', epoch, stream })
  trace.close(2)
  expect(trace.status()).toMatchObject({ complete: true, identities: 2, identityLimit: TRACE_IDENTITY_LIMIT })
  expect(JSON.stringify(trace.snapshot())).not.toContain(id)
  trace.enable(identity)
  expect(trace.status().identities).toBe(0)
  for (let i = 0; i < TRACE_IDENTITY_LIMIT; i++) {
    expect(trace.alias('burst', `00000000-0000-4000-8000-${i.toString(16).padStart(12, '0')}`)).toBe(i + 1)
  }
  expect(trace.alias('incarnation', id)).toBe(0)
  trace.close(3)
  expect(trace.status()).toMatchObject({ complete: false, rejected: 1, identities: TRACE_IDENTITY_LIMIT })
})
