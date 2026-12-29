// Checks retained evidence without importing client decisions or its trace implementation.
export function verifyDebugTrace(input: unknown, expected: { run: string; source: string; method: string; build: string },
  required: { event: string; values: Record<string, unknown> }[]) {
  const snapshot = input as { status: { complete: boolean; closed: boolean; attempted: number; written: number;
    dropped: number; rejected: number; identity: typeof expected }; records: { ordinal: number; at: number; event: string; values: Record<string, unknown> }[] }
  const { status, records } = snapshot
  if (!status.complete || !status.closed || status.dropped || status.rejected
    || status.attempted !== records.length || status.written !== records.length
    || Object.entries(expected).some(([key, value]) => status.identity[key as keyof typeof expected] !== value)
    || records[0]?.event !== 'trace_start' || records.at(-1)?.event !== 'trace_end'
    || records.some((record, i) => record.ordinal !== i + 1)) throw new Error('Incomplete or mismatched debug evidence')
  for (const record of records) {
    if (record.event === 'producer' && record.values.action === 'enqueue'
      && (!Number.isSafeInteger(record.values.ready) || Number(record.values.ready) < 0
        || !Number.isSafeInteger(record.at) || Number(record.values.ready) > record.at)) {
      throw new Error('Invalid producer-ready clock order')
    }
  }
  let previous = -1
  for (const fact of required) {
    const index = records.findIndex((record, i) => i > previous && record.event === fact.event
      && Object.entries(fact.values).every(([key, value]) => record.values[key] === value))
    if (index < 0) throw new Error('Missing ordered scenario observation')
    previous = index
  }
  return true
}
