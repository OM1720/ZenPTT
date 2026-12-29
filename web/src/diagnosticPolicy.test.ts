import { afterEach, expect, it, vi } from 'vitest'
import { DiagnosticPolicy } from './diagnosticPolicy'
import { Diagnostics } from './diagnostics'

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('renews the same session, expires after 90 seconds offline and clears on explicit off', async () => {
  vi.useFakeTimers()
  let enabled: boolean | undefined = true
  const fetch = vi.fn(async () => enabled === undefined
    ? new Response(null, { status: 404 }) : Response.json({ enabled }))
  vi.stubGlobal('fetch', fetch)
  const diagnostics = new Diagnostics('/diagnostics', 'test')
  diagnostics.voiceBusy(true)
  const policy = new DiagnosticPolicy('/diagnostics/policy', value => diagnostics.setEnabled(value))
  try {
    policy.start()
    await vi.advanceTimersByTimeAsync(0)
    const sessionId = diagnostics.sessionId
    expect(sessionId).toBeTruthy()
    await vi.advanceTimersByTimeAsync(20_000)
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(diagnostics.sessionId).toBe(sessionId)
    enabled = undefined
    await vi.advanceTimersByTimeAsync(89_999)
    expect(diagnostics.enabled).toBe(true)
    await vi.advanceTimersByTimeAsync(1)
    expect(diagnostics.snapshot()).toMatchObject({ enabled: false, pending: false, events: [] })
    enabled = true
    policy.refresh()
    await vi.advanceTimersByTimeAsync(0)
    expect(diagnostics.sessionId).not.toBe(sessionId)
    enabled = false
    policy.refresh()
    await vi.advanceTimersByTimeAsync(0)
    expect(diagnostics.snapshot()).toMatchObject({ enabled: false, pending: false, events: [] })
  } finally { policy.stop() }
})

it('rejects a late response and expires before refreshing on wake', async () => {
  vi.useFakeTimers()
  let now = 0
  let respond: (response: Response) => void = () => {}
  const fetch = vi.fn(() => new Promise<Response>(resolve => { respond = resolve }))
  vi.stubGlobal('fetch', fetch)
  const apply = vi.fn()
  const policy = new DiagnosticPolicy('/diagnostics/policy', apply, () => now)
  try {
    policy.start()
    policy.refresh()
    expect(fetch).toHaveBeenCalledTimes(1)
    await vi.advanceTimersByTimeAsync(5_000)
    now = 5_000
    respond(Response.json({ enabled: true }))
    await vi.advanceTimersByTimeAsync(0)
    expect(apply).not.toHaveBeenCalled()
    policy.refresh()
    respond(Response.json({ enabled: true }))
    await vi.advanceTimersByTimeAsync(0)
    expect(apply).toHaveBeenLastCalledWith(true, undefined, true)
    now += 90_000
    policy.refresh()
    expect(apply).toHaveBeenLastCalledWith(false, undefined, false)
    const stale = respond
    policy.stop()
    policy.start()
    stale(Response.json({ enabled: true }))
    await vi.advanceTimersByTimeAsync(0)
    expect(apply).toHaveBeenLastCalledWith(false, undefined, false)
  } finally { policy.stop() }
})
