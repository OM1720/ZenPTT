import vm from 'node:vm'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
const source = readFileSync(new URL('./check-browser-clock.mjs', import.meta.url), 'utf8')
const worklet = source.split('const worklet = `')[1].split('`')[0]
let Probe
const sandbox = { currentFrame: 0, AudioWorkletProcessor: class { constructor() { this.port = {} } },
  registerProcessor: (_name, cls) => { Probe = cls } }
vm.createContext(sandbox); vm.runInContext(worklet, sandbox)
const probe = new Probe()
for (let block = 0; block < 5; block++) {
  sandbox.currentFrame = (block === 2 ? 1 : block) * 128
  probe.process([[Float32Array.from({ length: 128 }, (_, i) => (block * 128 + i + 1) / 16777216)]])
}
assert.equal(probe.samples, 640); assert.equal(probe.sampleErrors, 0)
assert.equal(probe.rows[2][1], 128); assert.equal(probe.rows[3][1], 384)
probe.process([[Float32Array.from({ length: 128 }, (_, i) => (769 + i) / 16777216)]])
assert.equal(probe.sampleErrors, 1)
assert.equal(probe.errors[0].expected, 641); assert.equal(probe.errors[0].actual, 769)
console.log('Clock diagnostic: stale counter distinguished from missing PCM in controlled fixture')
