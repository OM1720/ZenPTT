import { describe, expect, it } from 'vitest'
import { UplinkBuffer } from './recovery'
import { decodeMedia, UPLINK } from './protocol'
const id = '00112233-4455-6677-8899-aabbccddeeff'
describe('immutable sender custody', () => {
  it('retains first-ready labels and exact payload across ACK and retry', () => {
    const b = new UplinkBuffer(id, 0), original = new Uint8Array([1, 2, 3])
    b.append(original, 200); original.fill(9); b.append(new Uint8Array([4]), 270)
    expect(decodeMedia(b.envelope()!.bytes, UPLINK).frames[0]).toEqual({ sourceTimestampMs: 200, payload: new Uint8Array([1, 2, 3]) })
    b.acknowledge(1); b.sendCursor = 2; b.rewind()
    expect(decodeMedia(b.envelope()!.bytes, UPLINK).frames).toEqual([{ sourceTimestampMs: 270, payload: new Uint8Array([4]) }])
    expect(b.acknowledge(0)).toBe(false); expect(() => b.acknowledge(3)).toThrow()
  })
  it('expires strictly after ready plus H and retains skip until ACK without changing F', () => {
    const b = new UplinkBuffer(id, 0); b.append(new Uint8Array([1]), 200); b.append(new Uint8Array([2]), 270)
    b.expire(5199); expect(b.frames.size).toBe(2); b.expire(5200); expect(b.frames.size).toBe(2)
    b.expire(5201); expect([...b.frames.keys()]).toEqual([1]); expect(b.pendingSkip).toBe(1)
    b.rewind(); expect(b.pendingSkip).toBe(1); b.acknowledge(1); expect(b.pendingSkip).toBe(0)
    b.end(); expect(b.finalSequence).toBe(2); expect(() => b.append(new Uint8Array([3]), 280)).toThrow()
  })
  it('removes only an invalid timestamp range, retains earlier live frames and actual produced count', () => {
    const b = new UplinkBuffer(id, 0)
    for (let i = 0; i < 3; i++) b.append(new Uint8Array([i]), i * 20)
    b.reject(1, 2); expect([...b.frames.keys()]).toEqual([0, 2]); expect(b.pendingSkip).toBe(0)
    b.acknowledge(3); b.end(); expect(b.finalSequence).toBe(3)
  })
  it('bounds M and byte groups without a nominal-age retention cap', () => {
    const b = new UplinkBuffer(id, 0)
    for (let i = 0; i < 3000; i++) b.append(new Uint8Array(1275).fill(i), 0)
    expect(() => b.append(new Uint8Array([1]), 0)).toThrow()
    expect(b.envelope()!.byteFull).toBe(true)
    let count = 0
    for (let e = b.envelope(); e; e = b.envelope()) { expect(e.bytes.length).toBeLessThanOrEqual(4096); count += e.count; b.sendCursor = e.next }
    expect(count).toBe(3000)
  })
})
